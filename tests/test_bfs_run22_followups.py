"""Regression tests for BFS run 22 (#439): F-2201 shared Route pacing and readable probe errors."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import app.destinations.test_service as destination_test_service
from app.rate_limit.destination_limiter import DestinationRateLimiter
from app.rate_limit.process_destination_limiter import get_process_destination_rate_limiter
from app.rate_limit.shared_pacing import SharedRoutePacing
from app.runtime.errors import DestinationSendError, SourceFetchError

_WORKER = """
import sys, time
from app.rate_limit.process_destination_limiter import get_process_destination_rate_limiter
limiter = get_process_destination_rate_limiter()
sys.stdin.readline()
for _ in range(6):
    now = time.monotonic()
    print(now + limiter.reserve_event(901, per_second=5.0, burst_size=1, now=now))
"""


def test_route_rate_holds_across_worker_processes(tmp_path: Path) -> None:
    env = {**os.environ, "GDC_RUNTIME_DIR": str(tmp_path)}
    workers = [
        subprocess.Popen(
            [sys.executable, "-c", _WORKER],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=env,
            cwd=Path(__file__).resolve().parents[1],
        )
        for _ in range(3)
    ]
    send_times: list[float] = []
    for worker in workers:
        assert worker.stdin is not None
        worker.stdin.write("go\n")
        worker.stdin.flush()
    for worker in workers:
        out, _ = worker.communicate(timeout=60)
        assert worker.returncode == 0
        send_times += [float(line) for line in out.split()]

    send_times.sort()
    assert len(send_times) == 18
    gaps = [later - earlier for earlier, later in zip(send_times, send_times[1:], strict=False)]
    assert min(gaps) >= 0.2 - 1e-6


def test_two_limiters_share_one_bucket_and_a_changed_rate_starts_fresh(tmp_path: Path) -> None:
    first = DestinationRateLimiter(SharedRoutePacing(tmp_path))
    second = DestinationRateLimiter(SharedRoutePacing(tmp_path))
    assert first.reserve_event(1, per_second=1, burst_size=1, now=100.0) == 0.0
    assert second.reserve_event(1, per_second=1, burst_size=1, now=100.0) == 1.0
    assert first.reserve_event(1, per_second=1, burst_size=1, now=100.0) == 2.0
    assert second.reserve_event(2, per_second=1, burst_size=1, now=100.0) == 0.0
    assert first.reserve_event(1, per_second=10, burst_size=1, now=100.0) == 0.0


def test_pacing_still_holds_in_the_process_without_a_usable_directory(tmp_path: Path) -> None:
    blocked = tmp_path / "file"
    blocked.write_text("not a directory", encoding="utf-8")
    limiter = DestinationRateLimiter(SharedRoutePacing(blocked))
    assert limiter.reserve_event(1, per_second=1, burst_size=1, now=5.0) == 0.0
    assert limiter.reserve_event(1, per_second=1, burst_size=1, now=5.0) == 1.0


def test_process_limiter_uses_shared_pacing() -> None:
    assert isinstance(get_process_destination_rate_limiter()._shared_pacing, SharedRoutePacing)


def test_connection_errors_are_shown_without_the_errno_number(monkeypatch) -> None:
    text = "Syslog TCP send failed: [Errno 111] Connection refused"
    assert str(DestinationSendError(text)) == "Syslog TCP send failed: Connection refused"
    assert str(SourceFetchError(text)) == "Syslog TCP send failed: Connection refused"
    monkeypatch.setattr(
        destination_test_service, "_probe_by_type", lambda *_: {"success": False, "message": text}
    )
    result = destination_test_service.run_destination_connectivity_probe("SYSLOG_TCP", {})
    assert result == {"success": False, "message": "Syslog TCP send failed: Connection refused"}
