"""Root-side native nginx apply helper (systemd oneshot consumer).

``datarelay-control-nginx-apply.path`` starts
``python -m app.platform_admin.native_nginx_helper apply`` as root whenever
the unprivileged API publishes ``requests/<uuid>.json``. This module is the
host adapter for :mod:`app.platform_admin.native_nginx_transaction`:

* serializes with installer lifecycle operations through the canonical
  ``/opt/datarelay-control/.install.lock``;
* recovers an interrupted apply from its durable journal before accepting
  another request, and stops processing when recovery cannot be verified;
* validates every request from a pinned directory descriptor (no symlinks,
  owner, size, exact keys, reserved ports) via ``read_request_at``;
* takes render inputs (API/PostgreSQL ports, TLS paths, server name) from
  the root-owned env file and install state, never from the request;
* refuses a listener port held by a process other than nginx;
* backs up and atomically rewrites only helper-owned files: the active site
  ``site/site.conf`` (included by the installer-owned, constant
  ``/etc/nginx/conf.d/datarelay-control.conf`` stub) and ``site/active.json``
  (live listener ports and TLS state), runs ``nginx -t`` and reloads;
* writes a root-owned ``results/<uuid>.json`` and removes the request.

The installer-owned env file and site stub are never modified, so lifecycle
admission (config and site receipts) is unaffected by a runtime apply. All
paths live under ``/etc/datarelay-control/nginx-apply`` whose ancestors are
root-owned.

No shell is used and no exception text reaches a result (it can contain
secret values).
"""
from __future__ import annotations

from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import stat
import subprocess
import sys
import tempfile
import time
from typing import Callable
from urllib.parse import urlsplit

from app.platform_admin.native_nginx_apply import (
    ApplyRequest,
    ApplyResult,
    ProtocolError,
    canonical_id,
    read_request_at,
)
from app.platform_admin.native_nginx_transaction import (
    ConfigCheck,
    NativeRenderContext,
    RecoveryRequired,
    apply_transaction,
)

SERVICE_ACCOUNT = "datarelay-control"
MAX_TRUSTED_BYTES = 1024 * 1024
LOCK_WAIT_SECONDS = 30.0
RESULT_RETENTION_SECONDS = 24 * 3600
_CERT_FAILURE_MARKERS = (
    "cannot load certificate",
    "cannot load certificate key",
    "ssl_ctx_use_certificate",
    "ssl_ctx_use_privatekey",
    "pem_read_bio",
)

Runner = Callable[[list[str]], subprocess.CompletedProcess]
ListenerOwners = Callable[[int], set[str]]


@dataclass(frozen=True)
class HelperPaths:
    queue: Path = Path("/etc/datarelay-control/nginx-apply")
    env_file: Path = Path("/etc/datarelay-control/datarelay-control.env")
    install_root: Path = Path("/opt/datarelay-control")
    # Owner of the host files and of results; root on a real host.
    root_uid: int = 0

    @property
    def requests(self) -> Path:
        return self.queue / "requests"

    @property
    def results(self) -> Path:
        return self.queue / "results"

    @property
    def journal(self) -> Path:
        return self.queue / "journal"

    @property
    def site(self) -> Path:
        return self.queue / "site" / "site.conf"

    @property
    def active(self) -> Path:
        return self.queue / "site" / "active.json"


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=120,
                          env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"})


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_trusted(path: Path, owner_uid: int) -> tuple[bytes, os.stat_result]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid
                or info.st_nlink != 1 or info.st_size > MAX_TRUSTED_BYTES):
            raise RecoveryRequired("untrusted host file")
        data = handle.read(MAX_TRUSTED_BYTES + 1)
    if len(data) > MAX_TRUSTED_BYTES:
        raise RecoveryRequired("host file too large")
    return data, info


def _atomic_write(path: Path, data: bytes, *, mode: int, uid: int, gid: int) -> None:
    parent = path.parent
    if parent.is_symlink() or not parent.is_dir():
        raise RecoveryRequired("untrusted destination directory")
    fd, name = tempfile.mkstemp(prefix=".drc-apply-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            info = os.fstat(handle.fileno())
            if (info.st_uid, info.st_gid) != (uid, gid):
                os.fchown(handle.fileno(), uid, gid)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)
    _fsync_dir(parent)


def parse_env(raw: bytes) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in raw.decode("utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def active_state(raw: bytes) -> dict:
    """Validate ``site/active.json`` (live listener state)."""
    value = json.loads(raw)
    keys = {"schema_version", "http_port", "https_port", "tls_enabled", "redirect_http_to_https",
            "tls_active", "site_sha256", "request_id"}
    if (type(value) is not dict or set(value) != keys or value["schema_version"] != 1
            or any(type(value[k]) is not int or not 1 <= value[k] <= 65535 for k in ("http_port", "https_port"))
            or any(type(value[k]) is not bool for k in ("tls_enabled", "redirect_http_to_https", "tls_active"))):
        raise RecoveryRequired("invalid active listener state")
    return value


def encode_active(*, http_port: int, https_port: int, tls_enabled: bool, redirect: bool,
                  site: bytes, request_id: str | None) -> bytes:
    value = {"schema_version": 1, "http_port": http_port, "https_port": https_port,
             "tls_enabled": tls_enabled, "redirect_http_to_https": redirect,
             "tls_active": b"ssl_certificate " in site, "site_sha256": _sha(site),
             "request_id": request_id}
    raw = (json.dumps(value, sort_keys=True) + "\n").encode()
    active_state(raw)
    return raw


def _int_setting(values: dict[str, str], key: str, default: int) -> int:
    raw = values.get(key, "")
    if not raw:
        return default
    if not raw.isdecimal() or not 1 <= int(raw) <= 65535:
        raise RecoveryRequired("invalid port setting")
    return int(raw)


def load_context(paths: HelperPaths) -> NativeRenderContext:
    """Render inputs come only from root-owned host configuration."""
    env, _ = _read_trusted(paths.env_file, paths.root_uid)
    values = parse_env(env)
    api_port = _int_setting(values, "GDC_UPSTREAM_API_PORT", 18000)
    db_port = urlsplit(values.get("DATABASE_URL", "")).port or 5432
    server_name = values.get("GDC_NGINX_SERVER_NAME", "")
    if not server_name:
        try:
            state, _ = _read_trusted(paths.install_root / ".install-host.json", paths.root_uid)
            plan = json.loads(state).get("install_plan") or json.loads(state).get("plan") or {}
            server_name = str(plan.get("server_name") or "_")
        except (OSError, ValueError, RecoveryRequired):
            server_name = "_"
    cert = values.get("GDC_TLS_CERT_PATH", "/var/lib/datarelay-control/tls/server.crt")
    key = values.get("GDC_TLS_KEY_PATH", "/var/lib/datarelay-control/tls/server.key")
    try:
        ipv6 = bool(Path("/proc/net/if_inet6").read_text().strip())
    except OSError:
        ipv6 = False
    return NativeRenderContext(api_port=api_port, postgres_port=db_port, server_name=server_name,
                               cert_path=cert, key_path=key, ipv6_enabled=ipv6)


# How long a reload may take to move nginx onto the recorded listeners.
RELOAD_SETTLE_SECONDS = 15.0


def listener_owners(port: int) -> set[str]:
    """Process names holding a TCP listener on ``port`` (read from /proc)."""
    inodes: set[str] = set()
    for name in ("tcp", "tcp6"):
        try:
            rows = Path("/proc/net", name).read_text().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) < 10 or fields[3] != "0A":
                continue
            if int(fields[1].rsplit(":", 1)[1], 16) == port:
                inodes.add(f"socket:[{fields[9]}]")
    owners: set[str] = set()
    if not inodes:
        return owners
    for pid in os.listdir("/proc"):
        if not pid.isdecimal():
            continue
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(f"/proc/{pid}/fd/{fd}") in inodes:
                    owners.add(Path(f"/proc/{pid}/comm").read_text().strip() or "?")
            except OSError:
                continue
    # A listener whose owner cannot be resolved is treated as foreign.
    return owners or {"?"}


@dataclass
class HostAdapter:
    """ApplyHost implementation; caller holds the lifecycle lock."""

    paths: HelperPaths
    run: Runner = _run
    owners: ListenerOwners = listener_owners
    request: ApplyRequest | None = None

    def preflight(self, request: ApplyRequest, context: NativeRenderContext) -> None:
        self.request = request
        for path in (self.paths.site, self.paths.active, self.paths.env_file):
            _read_trusted(path, self.paths.root_uid)
        for port in (request.http_port, request.https_port):
            foreign = self.owners(port) - {"nginx"}
            if foreign:
                raise ApplyRefused("listener port is held by another process")

    def backup(self) -> dict:
        assert self.request is not None
        site, site_info = _read_trusted(self.paths.site, self.paths.root_uid)
        active, active_info = _read_trusted(self.paths.active, self.paths.root_uid)
        journal = self.paths.journal
        root = self.paths.root_uid
        _atomic_write(journal / "site.bak", site, mode=0o600, uid=root, gid=os.getegid())
        _atomic_write(journal / "active.bak", active, mode=0o600, uid=root, gid=os.getegid())
        record = {"schema_version": 1, "request_id": self.request.request_id,
                  "site": _meta(site, site_info), "active": _meta(active, active_info)}
        _atomic_write(journal / "inflight.json", json.dumps(record, sort_keys=True).encode(),
                      mode=0o600, uid=root, gid=os.getegid())
        return {"site": site, "active": active, "meta_site": record["site"],
                "meta_active": record["active"]}

    def install_config(self, body: str) -> None:
        _, info = _read_trusted(self.paths.site, self.paths.root_uid)
        _atomic_write(self.paths.site, body.encode("utf-8"), mode=stat.S_IMODE(info.st_mode),
                      uid=info.st_uid, gid=info.st_gid)

    def test_config(self) -> ConfigCheck:
        result = self.run(["/usr/sbin/nginx", "-t"])
        output = ((result.stdout or "") + (result.stderr or ""))
        lowered = output.lower()
        ok = result.returncode == 0 and "conflicting server name" not in lowered
        cert_failure = (not ok) and any(marker in lowered for marker in _CERT_FAILURE_MARKERS)
        return ConfigCheck(ok=ok, certificate_failure=cert_failure, detail=output[-4096:])

    def persist_ports(self, http_port: int, https_port: int) -> None:
        """Record the live listener state; the env file stays installer-owned."""
        assert self.request is not None
        site, _ = _read_trusted(self.paths.site, self.paths.root_uid)
        _, info = _read_trusted(self.paths.active, self.paths.root_uid)
        body = encode_active(http_port=http_port, https_port=https_port,
                             tls_enabled=self.request.tls_enabled,
                             redirect=self.request.redirect_http_to_https,
                             site=site, request_id=self.request.request_id)
        _atomic_write(self.paths.active, body, mode=stat.S_IMODE(info.st_mode),
                      uid=info.st_uid, gid=info.st_gid)

    def reload(self) -> bool:
        """Reload nginx and confirm it now listens on the recorded ports.

        ``systemctl reload`` only signals the master; a listener that cannot
        be bound leaves the old configuration running. ``active.json`` holds
        the intended ports at this point (the new ones on apply, the restored
        ones on rollback), so require nginx alone to hold them. An HTTP-only
        site has no HTTPS listener to wait for.
        """
        if self.run(["/usr/bin/systemctl", "reload", "nginx"]).returncode != 0:
            return False
        raw, _ = _read_trusted(self.paths.active, self.paths.root_uid)
        state = active_state(raw)
        ports = (state["http_port"], *((state["https_port"],) if state["tls_active"] else ()))
        deadline = time.monotonic() + RELOAD_SETTLE_SECONDS
        while True:
            if all(self.owners(port) == {"nginx"} for port in ports):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

    def restore(self, snapshot: dict) -> None:
        _restore_file(self.paths.site, snapshot["site"], snapshot["meta_site"])
        _restore_file(self.paths.active, snapshot["active"], snapshot["meta_active"])


class ApplyRefused(RuntimeError):
    pass


def _meta(data: bytes, info: os.stat_result) -> dict:
    return {"sha256": _sha(data), "mode": stat.S_IMODE(info.st_mode), "uid": info.st_uid, "gid": info.st_gid}


def _restore_file(path: Path, data: bytes, meta: dict) -> None:
    if _sha(data) != meta["sha256"]:
        raise RecoveryRequired("backup digest differs")
    _atomic_write(path, data, mode=meta["mode"], uid=meta["uid"], gid=meta["gid"])


def _clear_journal(paths: HelperPaths) -> None:
    for name in ("inflight.json", "site.bak", "active.bak"):
        (paths.journal / name).unlink(missing_ok=True)
    _fsync_dir(paths.journal)


def write_result(paths: HelperPaths, request_id: str, result: ApplyResult) -> Path:
    canonical_id(request_id)
    target = paths.results / f"{request_id}.json"
    _atomic_write(target, result.encode(), mode=0o644, uid=paths.root_uid,
                  gid=paths.results.stat().st_gid)
    return target


def recover(paths: HelperPaths, run: Runner = _run,
            owners: ListenerOwners = listener_owners) -> str | None:
    """Restore an interrupted apply; raise RecoveryRequired if unverifiable."""
    inflight = paths.journal / "inflight.json"
    if not inflight.exists() and not inflight.is_symlink():
        return None
    raw, _ = _read_trusted(inflight, paths.root_uid)
    record = json.loads(raw)
    request_id = canonical_id(record["request_id"])
    site, _ = _read_trusted(paths.journal / "site.bak", paths.root_uid)
    active, _ = _read_trusted(paths.journal / "active.bak", paths.root_uid)
    _restore_file(paths.site, site, record["site"])
    _restore_file(paths.active, active, record["active"])
    adapter = HostAdapter(paths, run=run, owners=owners)
    if not adapter.test_config().ok or not adapter.reload():
        raise RecoveryRequired("restored nginx configuration did not validate or reload")
    if not (paths.results / f"{request_id}.json").exists():
        write_result(paths, request_id, ApplyResult(
            "failed", False, "An interrupted apply was rolled back; previous configuration restored."))
    (paths.requests / f"{request_id}.json").unlink(missing_ok=True)
    _clear_journal(paths)
    return request_id


def _pending(paths: HelperPaths, dir_fd: int) -> list[str]:
    rows = []
    for name in os.listdir(dir_fd):
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        rows.append((info.st_mtime_ns, name))
    return [name for _, name in sorted(rows)]


def _discard(paths: HelperPaths, dir_fd: int, name: str, message: str) -> None:
    try:
        request_id = canonical_id(name[:-5]) if name.endswith(".json") else None
    except ProtocolError:
        request_id = None
    if request_id and not (paths.results / name).exists():
        write_result(paths, request_id, ApplyResult("failed", False, message))
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass


class _Lock:
    def __init__(self, paths: HelperPaths, wait: float):
        self.paths, self.wait, self.fd = paths, wait, None

    def __enter__(self) -> bool:
        lock = self.paths.install_root / ".install.lock"
        fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != self.paths.root_uid
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            os.close(fd)
            raise RecoveryRequired("untrusted lifecycle lock")
        self.fd = fd
        deadline = time.monotonic() + self.wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.5)

    def __exit__(self, *exc) -> None:
        if self.fd is not None:
            os.close(self.fd)


def _prune_results(paths: HelperPaths) -> None:
    cutoff = time.time() - RESULT_RETENTION_SECONDS
    for item in paths.results.iterdir():
        try:
            if item.is_file() and not item.is_symlink() and item.lstat().st_mtime < cutoff:
                item.unlink()
        except OSError:
            continue


def process_queue(paths: HelperPaths, *, service_uid: int, run: Runner = _run,
                  owners: ListenerOwners = listener_owners,
                  lock_wait: float = LOCK_WAIT_SECONDS) -> list[tuple[str, str]]:
    """Process every pending request oldest first; return (request_id, status)."""
    processed: list[tuple[str, str]] = []
    dir_fd = os.open(paths.requests, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with _Lock(paths, lock_wait) as locked:
            if not locked:
                for name in _pending(paths, dir_fd):
                    _discard(paths, dir_fd, name,
                             "Another lifecycle operation is running; try again later.")
                return processed
            recovered = recover(paths, run, owners)
            if recovered:
                processed.append((recovered, "failed"))
            context = load_context(paths)
            for name in _pending(paths, dir_fd):
                try:
                    request = read_request_at(dir_fd, name, service_uid=service_uid,
                                              api_port=context.api_port,
                                              postgres_port=context.postgres_port)
                except (ProtocolError, OSError, ValueError):
                    _discard(paths, dir_fd, name, "Request rejected by the apply helper.")
                    continue
                adapter = HostAdapter(paths, run=run, owners=owners)
                try:
                    adapter.preflight(request, context)
                except ApplyRefused:
                    _discard(paths, dir_fd, name,
                             "A requested listener port is in use by another process; nothing changed.")
                    continue
                result = apply_transaction(request, context, adapter)
                write_result(paths, request.request_id, result)
                os.unlink(name, dir_fd=dir_fd)
                _clear_journal(paths)
                processed.append((request.request_id, result.status))
            _prune_results(paths)
    finally:
        os.close(dir_fd)
    return processed


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args != ["apply"]:
        print("usage: python -m app.platform_admin.native_nginx_helper apply", file=sys.stderr)
        return 2
    if os.geteuid() != 0:
        print("NATIVE_NGINX_APPLY=REFUSED: root required", file=sys.stderr)
        return 3
    paths = HelperPaths()
    try:
        service_uid = pwd.getpwnam(SERVICE_ACCOUNT).pw_uid
        processed = process_queue(paths, service_uid=service_uid)
    except RecoveryRequired as exc:
        # The reason is a fixed message from this module, never host data.
        print("NATIVE_NGINX_APPLY=RECOVERY_REQUIRED: " + str(exc), file=sys.stderr)
        return 6
    print("NATIVE_NGINX_APPLY=OK " + json.dumps({"processed": len(processed)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
