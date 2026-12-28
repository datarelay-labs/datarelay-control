"""Route pacing state shared by every process of one host.

The API runs several worker processes and the scheduler runs in its own process. A Route's
event rate must hold for all of them together, so the token bucket of a Route lives in a small
file in the runtime directory and is updated under an exclusive file lock (BFS F-2201).
"""

from __future__ import annotations

import fcntl
import hashlib
import logging
import math
import os
import struct
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path

from app.config import settings

logger = logging.getLogger(__name__)

PacingState = tuple[float, float, float, int]

_RECORD = struct.Struct("<dddq")


def _boot_id() -> str:
    # time.monotonic() restarts with the host, so state of an earlier boot must not be read.
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return ""


def _default_directory() -> Path:
    override = os.environ.get("GDC_RUNTIME_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(tempfile.gettempdir()) / f"gdc-runtime-{os.getuid()}"


class SharedRoutePacing:
    """One token bucket per Route, valid for all processes that use the same directory."""

    def __init__(self, directory: Path | None = None) -> None:
        self._directory = directory or _default_directory()
        identity = f"{settings.DATABASE_URL}|{_boot_id()}"
        self._prefix = f"route-pacing-{hashlib.sha256(identity.encode()).hexdigest()[:16]}-"
        self._lock = threading.Lock()
        self._files: dict[tuple[int, int], int] = {}
        self._warned = False

    def _open(self, route_id: int) -> int:
        key = (os.getpid(), route_id)
        fd = self._files.get(key)
        if fd is None:
            self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = self._directory / f"{self._prefix}{route_id}"
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
            self._files[key] = fd
        return fd

    def update(
        self, route_id: int, step: Callable[[PacingState | None], PacingState]
    ) -> PacingState | None:
        """Replace the Route's state with ``step(previous)``; None when no shared state is usable."""

        with self._lock:
            try:
                fd = self._open(route_id)
                # Threads of this process are serialized by the lock above, processes by flock.
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    raw = os.pread(fd, _RECORD.size, 0)
                    previous: PacingState | None = None
                    if len(raw) == _RECORD.size:
                        clock, tokens, rate, burst = _RECORD.unpack(raw)
                        if math.isfinite(clock) and math.isfinite(tokens):
                            previous = (clock, tokens, rate, burst)
                    current = step(previous)
                    os.pwrite(fd, _RECORD.pack(*current), 0)
                    return current
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError as exc:
                if not self._warned:
                    self._warned = True
                    logger.warning(
                        "%s",
                        {"stage": "route_rate_limit", "shared_pacing_unavailable": type(exc).__name__},
                    )
                return None

    def clear(self) -> None:
        """Forget all state (tests only)."""

        with self._lock:
            for fd in self._files.values():
                os.close(fd)
            self._files.clear()
            for path in self._directory.glob(f"{self._prefix}*"):
                path.unlink(missing_ok=True)
