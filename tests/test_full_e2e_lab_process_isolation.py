"""Process-ownership contract for the e2e lab fault-injection harness (e2e/lab/fault-inject.sh)."""

from __future__ import annotations

import os
import socket
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LAB_DIR = ROOT / "e2e" / "lab"
FAULT_SCRIPT = LAB_DIR / "fault-inject.sh"


def test_fault_inject_uses_same_process_ownership_contract() -> None:
    script = FAULT_SCRIPT.read_text(encoding="utf-8")
    assert "tracked_process_matches()" in script
    assert "terminate_tracked_process_group()" in script
    assert "nohup setsid python3 -m uvicorn" in script
    assert "nohup setsid python3 -m app.scheduler.standalone" in script
    assert "fuser -k" not in script
    assert "lsof -t -iTCP" not in script
    assert 'GDC_E2E_TEARDOWN' in script
    assert "--connect-timeout 1 --max-time 2" in script


def test_fault_inject_refuses_to_kill_unowned_api_listener(tmp_path: Path) -> None:
    pid_dir = tmp_path / "pids"
    log_dir = tmp_path / "logs"
    state_dir = tmp_path / "state"
    pid_dir.mkdir()
    log_dir.mkdir()
    state_dir.mkdir()

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = int(listener.getsockname()[1])
        env = os.environ.copy()
        env.update(
            {
                "GDC_E2E_API_PORT": str(port),
                "GDC_E2E_PID_DIR": str(pid_dir),
                "GDC_E2E_LOG_DIR": str(log_dir),
                "GDC_E2E_FAULT_STATE_DIR": str(state_dir),
            }
        )
        result = subprocess.run(
            [str(FAULT_SCRIPT), "start", "api"],
            cwd=ROOT,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=10,
            check=False,
        )
        # The test process still owns the listening socket after the harness refusal.
        assert listener.getsockname()[1] == port

    assert result.returncode != 0
    assert "refusing cross-worktree kill" in result.stdout


def test_fault_reset_teardown_mode_never_restarts_api_or_fixtures(tmp_path: Path) -> None:
    pid_dir = tmp_path / "pids"
    log_dir = tmp_path / "logs"
    state_dir = tmp_path / "state"
    pid_dir.mkdir()
    log_dir.mkdir()
    state_dir.mkdir()
    (state_dir / "api.active").write_text("api\n", encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "GDC_E2E_TEARDOWN": "1",
            "GDC_E2E_PID_DIR": str(pid_dir),
            "GDC_E2E_LOG_DIR": str(log_dir),
            "GDC_E2E_FAULT_STATE_DIR": str(state_dir),
        }
    )
    result = subprocess.run(
        [str(FAULT_SCRIPT), "reset"],
        cwd=ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=5,
        check=False,
    )

    assert result.returncode == 0
    assert "teardown mode" in result.stdout
    assert not (state_dir / "api.active").exists()
