"""Strict native nginx request/result protocol.

No subprocess, root activation or deployment-mode dispatch lives here. The
privileged consumer must independently validate every request.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import ctypes
import os
from pathlib import Path
import stat
import tempfile
import uuid

from app.platform_admin.network_config import RESERVED_PLATFORM_PORTS

MAX_REQUEST_BYTES = 4096
MAX_RESULT_BYTES = 32768
_REQUEST_KEYS = frozenset({
    "request_id", "action", "tls_enabled", "redirect_http_to_https",
    "http_port", "https_port",
})


class ProtocolError(ValueError):
    pass


def canonical_id(value: object) -> str:
    if type(value) is not str:
        raise ProtocolError("invalid request id")
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise ProtocolError("invalid request id") from None
    if str(parsed) != value or parsed.version != 4:
        raise ProtocolError("invalid request id")
    return value


def _unique_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ProtocolError("duplicate JSON key")
        obj[key] = value
    return obj


@dataclass(frozen=True)
class ApplyRequest:
    request_id: str
    action: str
    tls_enabled: bool
    redirect_http_to_https: bool
    http_port: int
    https_port: int

    def encode(self) -> bytes:
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True).encode("utf-8")


def decode_request(raw: bytes, *, api_port: int, postgres_port: int,
                   expected_id: str | None = None) -> ApplyRequest:
    if not raw or len(raw) > MAX_REQUEST_BYTES:
        raise ProtocolError("invalid request size")
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeError, ValueError, RecursionError):
        raise ProtocolError("invalid request JSON") from None
    if type(obj) is not dict or set(obj) != _REQUEST_KEYS:
        raise ProtocolError("invalid request fields")
    rid = canonical_id(obj["request_id"])
    if expected_id is not None and rid != expected_id:
        raise ProtocolError("request filename mismatch")
    if obj["action"] != "apply":
        raise ProtocolError("unsupported action")
    for key in ("tls_enabled", "redirect_http_to_https"):
        if type(obj[key]) is not bool:
            raise ProtocolError("invalid boolean")
    ports = (obj["http_port"], obj["https_port"])
    if any(type(p) is not int or not 1 <= p <= 65535 for p in ports):
        raise ProtocolError("invalid listener port")
    reserved = RESERVED_PLATFORM_PORTS | {api_port, postgres_port}
    if len(set(ports)) != 2 or reserved.intersection(ports):
        raise ProtocolError("listener port conflict")
    if obj["redirect_http_to_https"] and not obj["tls_enabled"]:
        raise ProtocolError("redirect requires TLS")
    return ApplyRequest(**obj)


def new_request(*, tls_enabled: bool, redirect_http_to_https: bool,
                http_port: int, https_port: int, api_port: int,
                postgres_port: int) -> ApplyRequest:
    request = ApplyRequest(str(uuid.uuid4()), "apply", tls_enabled,
                           redirect_http_to_https, http_port, https_port)
    return decode_request(request.encode(), api_port=api_port, postgres_port=postgres_port)


def read_request_at(directory_fd: int, filename: str, *, service_uid: int,
                    api_port: int, postgres_port: int) -> ApplyRequest:
    """Read via a pinned directory descriptor; never follow a request symlink."""
    if not filename.endswith(".json"):
        raise ProtocolError("invalid request filename")
    rid = canonical_id(filename[:-5])
    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                 dir_fd=directory_fd)
    with os.fdopen(fd, "rb") as handle:
        before = os.fstat(handle.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != service_uid
            or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) != 0o600
            or not 0 < before.st_size <= MAX_REQUEST_BYTES):
            raise ProtocolError("unsafe request file")
        raw = handle.read(MAX_REQUEST_BYTES + 1)
        after = os.fstat(handle.fileno())
        if (before.st_mtime_ns, before.st_ctime_ns, before.st_size) != (
            after.st_mtime_ns, after.st_ctime_ns, after.st_size
        ):
            raise ProtocolError("request changed during read")
    return decode_request(raw, expected_id=rid, api_port=api_port, postgres_port=postgres_port)


def publish_request(directory: Path, request: ApplyRequest, *,
                    api_port: int, postgres_port: int) -> Path:
    """Publish a complete snapshot, without overwriting an existing UUID."""
    raw = request.encode()
    decode_request(raw, api_port=api_port, postgres_port=postgres_port)
    filename = canonical_id(request.request_id) + ".json"
    # Temporary files are created outside the watched request directory, so a
    # DirectoryNotEmpty trigger never wakes on a partially written request.
    staging = directory.parent / "staging"
    fd, name = tempfile.mkstemp(prefix=".nginx-", dir=staging)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        # Linux renameat2(RENAME_NOREPLACE) is atomic and no-clobber.
        # Refuse unsupported filesystems rather than publishing a partial file.
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = libc.renameat2
        renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        renameat2.restype = ctypes.c_int
        if renameat2(-100, os.fsencode(name), -100, os.fsencode(directory / filename), 1):
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
    finally:
        Path(name).unlink(missing_ok=True)
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return directory / filename


@dataclass(frozen=True)
class ApplyResult:
    """TLS state is authoritative only for an applied result."""

    status: str
    tls_active: bool
    message: str
    nginx_test_output: str = ""

    def encode(self) -> bytes:
        if type(self.status) is not str or self.status not in {"applied", "failed", "pending"} or type(self.tls_active) is not bool:
            raise ProtocolError("invalid result")
        value = asdict(self)
        value["message"] = self.message.encode("utf-8")[:512].decode("utf-8", errors="ignore")
        value["nginx_test_output"] = self.nginx_test_output.encode("utf-8")[:4096].decode("utf-8", errors="ignore")
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

def decode_result(raw: bytes) -> ApplyResult:
    if not raw or len(raw) > MAX_RESULT_BYTES:
        raise ProtocolError("invalid result size")
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeError, ValueError, RecursionError):
        raise ProtocolError("invalid result JSON") from None
    if type(obj) is not dict or set(obj) != {"status", "tls_active", "message", "nginx_test_output"}:
        raise ProtocolError("invalid result fields")
    if type(obj["status"]) is not str or obj["status"] not in {"applied", "failed", "pending"}:
        raise ProtocolError("invalid result status")
    if type(obj["tls_active"]) is not bool:
        raise ProtocolError("invalid TLS state")
    for key, limit in (("message", 512), ("nginx_test_output", 4096)):
        try:
            valid = type(obj[key]) is str and len(obj[key].encode("utf-8")) <= limit
        except UnicodeError:
            valid = False
        if not valid:
            raise ProtocolError("invalid result text")
    return ApplyResult(**obj)
