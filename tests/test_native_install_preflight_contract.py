"""Native installer platform admission is pure, fail-closed, and testable."""
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "scripts/native-install/lib/preflight.sh"
ENTRY = ROOT / "scripts/native-install/preflight.sh"


@pytest.mark.parametrize(
    ("os_text", "arch", "init", "systemd", "python", "expected"),
    [
        ('ID=ubuntu\nVERSION_ID="24.04"\n', "x86_64", "systemd", "systemd 255 (Ubuntu)", "Python 3.12.3", 0),
        ("ID='ubuntu'\nVERSION_ID='24.04'\n", "x86_64", "systemd", "systemd 256", "Python 3.12.9", 0),
        ("ID=ubuntu\nVERSION_ID=22.04\n", "x86_64", "systemd", "systemd 255", "Python 3.12.3", 3),
        ("ID=debian\nVERSION_ID=12\n", "x86_64", "systemd", "systemd 255", "Python 3.12.3", 3),
        ("ID=ubuntu\nVERSION_ID=24.04\n", "aarch64", "systemd", "systemd 255", "Python 3.12.3", 3),
        ("ID=ubuntu\nVERSION_ID=24.04\n", "x86_64", "init", "systemd 255", "Python 3.12.3", 3),
        ("ID=ubuntu\nVERSION_ID=24.04\n", "x86_64", "systemd", "systemd 254", "Python 3.12.3", 3),
        ("ID=ubuntu\nVERSION_ID=24.04\n", "x86_64", "systemd", "systemd 255", "Python 3.13.0", 3),
        ("ID=ubuntu\n", "x86_64", "systemd", "", "", 3),
        ("ID=ubuntu\nID=debian\nVERSION_ID=24.04\n", "x86_64", "systemd", "systemd 255", "Python 3.12.3", 3),
        ("ID=$(touch should-not-exist)\nVERSION_ID=24.04\n", "x86_64", "systemd", "systemd 255", "Python 3.12.3", 3),
    ],
)
def test_platform_matrix(tmp_path, os_text, arch, init, systemd, python, expected):
    fixture = tmp_path / "os-release"
    fixture.write_text(os_text)
    result = subprocess.run(
        ["bash", "-c", 'set -Eeuo pipefail; source "$1"; shift; native_check_platform "$@"',
         "preflight-test", str(LIB), str(fixture), arch, init, systemd, python],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    checks = [line for line in result.stdout.splitlines() if line.startswith(("PASS ", "FAIL "))]
    assert len(checks) == 5
    assert ("PLATFORM_PREFLIGHT=PASS" in result.stdout) == (expected == 0)
    assert fixture.read_text() == os_text
    assert list(tmp_path.iterdir()) == [fixture]


def test_public_entrypoint_rejects_fixture_override(tmp_path):
    result = subprocess.run(
        ["bash", str(ENTRY), "--os-release", str(tmp_path / "fake")],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 2
    assert list(tmp_path.iterdir()) == []
