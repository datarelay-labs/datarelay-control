"""State of the scheduler process, readable by the API processes.

A native install runs the scheduler as its own service, so process-local state in an API
worker always says "not started" (BFS F-1418). The scheduler writes a small file next to the
stream-run locks both services already share; readers ignore it once it stops being refreshed.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from app.runners.stream_runtime_lock import lock_directory

logger = logging.getLogger(__name__)

WRITE_INTERVAL_SECONDS = 5.0
_FRESH_FOR = timedelta(seconds=30)
_FILE_NAME = "scheduler-state.json"


def _state_path() -> Path:
    return lock_directory() / _FILE_NAME


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


def _parsed(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def write_scheduler_process_state(
    *,
    started_at: datetime,
    active_workers: int,
    retention: Any,
    partitions: Any,
    now: datetime | None = None,
) -> None:
    """Refresh the state file. A failed write is logged and never stops the scheduler."""

    result = partitions.last_result()
    state = {
        "seen_at": _iso(now or datetime.now(timezone.utc)),
        "started_at": _iso(started_at),
        "active_workers": int(active_workers),
        "retention": {
            "running": retention.is_running(),
            "started_at": _iso(retention.started_at),
            "last_tick_at": _iso(retention.last_tick_at()),
            "summary": retention.last_outcome_summary(),
            "metrics": retention.delivery_logs_cleanup_metrics(),
        },
        "partitions": {
            "running": partitions.is_running(),
            "started_at": _iso(partitions.started_at),
            "last_tick_at": _iso(partitions.last_tick_at()),
            "result": None
            if result is None
            else {
                "status": result.status,
                "message": result.message,
                "ensured_partitions": list(result.ensured_partitions),
                "orphan_partitions": list(result.orphan_partitions),
                "failures": list(result.failures),
            },
        },
    }
    path = _state_path()
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    try:
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        logger.warning("%s", {"stage": "scheduler_process_state_write_failed"}, exc_info=True)


def clear_scheduler_process_state() -> None:
    """Remove the state file on a clean stop, so readers do not wait for it to age out."""

    try:
        _state_path().unlink(missing_ok=True)
    except OSError:
        logger.warning("%s", {"stage": "scheduler_process_state_clear_failed"}, exc_info=True)


def read_scheduler_process_state(now: datetime | None = None) -> dict[str, Any] | None:
    """Return the scheduler process state, or None when no scheduler refreshed it recently."""

    try:
        state = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    seen_at = _parsed(state.get("seen_at")) if isinstance(state, dict) else None
    if seen_at is None or abs((now or datetime.now(timezone.utc)) - seen_at) > _FRESH_FOR:
        return None
    return state


class RemoteBackgroundThread:
    """Read-only view of a background thread that runs in the scheduler process."""

    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state

    @property
    def started_at(self) -> datetime | None:
        return _parsed(self._state.get("started_at"))

    def is_running(self) -> bool:
        return self._state.get("running") is True

    def last_tick_at(self) -> datetime | None:
        return _parsed(self._state.get("last_tick_at"))

    def last_outcome_summary(self) -> str | None:
        return self._state.get("summary")

    def delivery_logs_cleanup_metrics(self) -> dict[str, int] | None:
        return self._state.get("metrics")

    def last_result(self) -> SimpleNamespace | None:
        result = self._state.get("result")
        return SimpleNamespace(**result) if isinstance(result, dict) else None


def background_thread_view(local: Any | None, key: str) -> Any | None:
    """The local thread when it runs here, else the scheduler process's thread, else ``local``."""

    if local is not None and local.is_running():
        return local
    state = read_scheduler_process_state()
    remote = state.get(key) if state is not None else None
    return RemoteBackgroundThread(remote) if isinstance(remote, dict) else local
