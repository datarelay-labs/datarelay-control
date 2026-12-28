"""API side of the native nginx apply protocol.

The unprivileged API publishes one request into the root-owned queue and
waits a bounded time for the privileged helper's result. It never writes
nginx configuration, the native env file, or runs a subprocess. A missing
queue or a missing result is reported as ``unavailable`` / ``pending``,
never as success.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import stat
import time
from urllib.parse import urlparse

from app.config import settings
from app.platform_admin.native_nginx_apply import (
    MAX_RESULT_BYTES,
    ProtocolError,
    canonical_id,
    decode_result,
    new_request,
    publish_request,
)

DEFAULT_RESULT_TIMEOUT_SECONDS = 30.0
_POLL_INTERVAL_SECONDS = 0.25


@dataclass(frozen=True)
class NativeApplyOutcome:
    """``status`` is applied, failed, pending or unavailable."""

    status: str
    request_id: str | None
    tls_active: bool
    message: str
    nginx_test_output: str = ""

    @property
    def applied(self) -> bool:
        return self.status == "applied"


def request_directory() -> Path:
    return Path(settings.GDC_NATIVE_NGINX_REQUEST_DIR)


def result_directory() -> Path:
    return request_directory().parent / "results"


def native_api_port() -> int:
    return int(settings.GDC_UPSTREAM_API_PORT)


def native_postgres_port() -> int:
    try:
        port = urlparse(settings.DATABASE_URL).port
    except ValueError:
        port = None
    return int(port or 5432)


def _queue_available() -> bool:
    queue = request_directory()
    staging = queue.parent / "staging"
    return (
        queue.is_dir() and not queue.is_symlink()
        and staging.is_dir() and not staging.is_symlink()
        and os.access(queue, os.W_OK | os.X_OK) and os.access(staging, os.W_OK | os.X_OK)
    )


def active_listener_state() -> dict | None:
    """Live listener state recorded by the root helper (``site/active.json``).

    ``None`` when the native apply layout is absent or the file is not a
    root-owned regular file with a valid listener state.
    """
    path = request_directory().parent / "site" / "active.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_size > 4096:
                return None
            value = json.loads(handle.read(4097))
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict):
        return None
    ports = (value.get("http_port"), value.get("https_port"))
    if any(type(p) is not int or not 1 <= p <= 65535 for p in ports):
        return None
    flags = ("tls_enabled", "redirect_http_to_https", "tls_active")
    if any(type(value.get(name)) is not bool for name in flags):
        return None
    return {"http_port": ports[0], "https_port": ports[1], **{name: value[name] for name in flags}}


def active_listener_ports() -> tuple[int, int] | None:
    """Live listener ports recorded by the root helper, if any."""
    state = active_listener_state()
    return None if state is None else (state["http_port"], state["https_port"])


def _read_result(request_id: str) -> bytes | None:
    path = result_directory() / f"{canonical_id(request_id)}.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        # Results are written by the root helper only.
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_size > MAX_RESULT_BYTES:
            raise ProtocolError("unsafe result file")
        return handle.read(MAX_RESULT_BYTES + 1)


def request_native_nginx_apply(
    *,
    tls_enabled: bool,
    redirect_http_to_https: bool,
    http_port: int,
    https_port: int,
    timeout_seconds: float = DEFAULT_RESULT_TIMEOUT_SECONDS,
) -> NativeApplyOutcome:
    """Publish one apply request and wait for its result."""

    redirect = bool(redirect_http_to_https and tls_enabled)
    try:
        req = new_request(
            tls_enabled=bool(tls_enabled), redirect_http_to_https=redirect,
            http_port=int(http_port), https_port=int(https_port),
            api_port=native_api_port(), postgres_port=native_postgres_port(),
        )
    except ProtocolError as exc:
        return NativeApplyOutcome("failed", None, False, f"Invalid listener settings: {exc}.")
    if not _queue_available():
        return NativeApplyOutcome(
            "unavailable", None, False,
            "The native nginx apply queue is not available on this host; nothing was applied.",
        )
    try:
        publish_request(request_directory(), req, api_port=native_api_port(),
                        postgres_port=native_postgres_port())
    except (OSError, ProtocolError):
        return NativeApplyOutcome("failed", None, False, "Could not publish the nginx apply request.")

    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        try:
            raw = _read_result(req.request_id)
            if raw is not None:
                result = decode_result(raw)
                return NativeApplyOutcome(
                    result.status, req.request_id,
                    result.tls_active if result.status == "applied" else False,
                    result.message, result.nginx_test_output,
                )
        except (OSError, ProtocolError):
            return NativeApplyOutcome("failed", req.request_id, False,
                                      "The nginx apply result could not be verified.")
        if time.monotonic() >= deadline:
            return NativeApplyOutcome(
                "pending", req.request_id, False,
                "The nginx apply request is queued; no result has been recorded yet.",
            )
        time.sleep(_POLL_INTERVAL_SECONDS)
