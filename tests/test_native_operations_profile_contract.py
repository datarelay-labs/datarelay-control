"""Native profile is never a shortcut into an unqualified host operation."""
import importlib.util
import os
from pathlib import Path
import subprocess
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "scripts/native-install/operations-profile.sh"
RESTORE = ROOT / "scripts/test/run-native-restore-test.sh"
REPORT = ROOT / "scripts/test/native-restore-report.py"


def test_operations_profile_no_legacy_effect_paths():
    ops = yaml.safe_load((ROOT / ".engineering/project.yaml").read_text())["operations"]
    for key, mode in (("health_command", "health"), ("backup_command", "backup"),
                      ("restore_test_command", "restore-test"), ("upgrade_command", "upgrade"),
                      ("rollback_command", "rollback")):
        assert ops[key] == f"bash scripts/native-install/operations-profile.sh {mode}"
    for path in ops["runbook_paths"]:
        assert (ROOT / path).is_file()
    for path in (PROFILE, RESTORE):
        subprocess.run(["bash", "-n", str(path)], check=True)
        assert "docker " not in path.read_text()
    assert "operator.sh" in PROFILE.read_text()
    assert "args=(status " in PROFILE.read_text()
    assert "effect_contract" not in PROFILE.read_text()
    assert "assert r.get" not in PROFILE.read_text()
    workflow = yaml.safe_load((ROOT / ".github/workflows/backend-tests.yml").read_text())
    steps = workflow["jobs"]["pytest-full"]["steps"]
    step = next(step for step in steps if step.get("run") == "bash scripts/test/run-native-restore-test.sh")
    assert step["if"] == "needs.detect-paths.outputs.backend == 'true'"
    release = yaml.safe_load((ROOT / ".engineering/release.yaml").read_text())
    assert "bash scripts/test/run-native-restore-test.sh release-contract" in release["qualification_command"]
    assert 'native_release_context qualify' in RESTORE.read_text()
    assert '"$(git rev-parse HEAD)" == "$admitted_sha"' in RESTORE.read_text()


@pytest.mark.parametrize("operation", ["backup", "upgrade", "rollback"])
def test_public_effects_remain_refused(operation):
    result = subprocess.run(["bash", str(PROFILE), operation], capture_output=True, text=True, timeout=5)
    assert result.returncode == 3 and "NATIVE_OPERATION=NOT_QUALIFIED" in result.stderr
    assert not result.stdout


def test_no_unadmitted_host_or_restore_operation(tmp_path):
    env = {**os.environ, "ORIGINAL_BUNDLE": "", "TRUSTED_KEY": "", "PUBLISHER_PIN": "", "PUBLISHER": "",
           "RUNNER_ENVIRONMENT": "self-hosted", "RUNNER_TEMP": str(tmp_path)}
    for mode in ("health", "restore-test"):
        result = subprocess.run(["bash", str(PROFILE), mode], env=env, capture_output=True, text=True, timeout=5)
        assert result.returncode == 2 and "REFUSED" in result.stderr
    assert not list(tmp_path.iterdir())


def test_restore_report_requires_actual_named_pass(tmp_path):
    spec = importlib.util.spec_from_file_location("native_restore_report", REPORT)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    path = tmp_path / "result.xml"
    sha = "a" * 40
    case = '<testcase classname="tests.test_native_backup_contract" name="test_real_postgres_backup_and_empty_restore">{}</testcase>'
    for body, code, status, outcome in (
        (case.format(""), 0, "PASS", "passed"),
        (case.format("<skipped/>"), 0, "FAIL", "skipped"),
        (case.format("<failure/>"), 1, "FAIL", "failure"),
        (case.format("<error/>"), 1, "FAIL", "error"),
        (case.format(""), 1, "FAIL", "pytest-exit"),
        (case.format("") * 2, 0, "FAIL", "case-mismatch"),
        ("", 0, "FAIL", "case-mismatch"),
        ('<testcase name="other"/>', 0, "FAIL", "case-mismatch"),
    ):
        path.write_text("<testsuite>" + body + "</testsuite>")
        result = module.summarize(path, code, sha)
        assert result["status"] == status and result["checkout_sha"] == sha
        assert result["outcome"] == outcome and result["pytest_exit_code"] == code
        assert not result["installed_host_lifecycle_qualified"] and not result["release_authorized"]
    with pytest.raises(ValueError): module.summarize(path, 0, "invalid")
