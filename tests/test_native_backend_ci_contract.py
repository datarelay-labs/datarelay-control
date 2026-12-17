"""Native focused qualification contracts; no host database or fixture effects."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/test/run-native-backend.sh"
REPORT = ROOT / "scripts/test/native-backend-report.py"


def test_native_focused_workflow_uses_owned_native_cluster():
    doc = yaml.load((ROOT / ".github/workflows/backend-focused.yml").read_text(), Loader=yaml.BaseLoader)
    job = doc["jobs"]["pytest"]
    assert job["runs-on"] == "ubuntu-24.04" and "services" not in job
    assert "workflow_dispatch" in doc["on"]
    assert any("run-native-backend.sh" in step.get("run", "") for step in job["steps"])
    text = SCRIPT.read_text()
    for required in ("github-hosted", "git rev-parse HEAD", "git status --porcelain", "initdb", "SHOW data_directory", "CREATE DATABASE gdc_pytest", "scram-sha-256", "host gdc_pytest gdc 127.0.0.1/32", "GDC_NATIVE_TEST_ONLY=1", "not wiremock_integration", "pg_ctl", "exit-status"):
        assert required in text
    assert "docker " not in text and "docker compose" not in text
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def test_native_runner_refuses_nonhosted_before_creating_evidence(tmp_path):
    import os
    env = dict(os.environ, RUNNER_ENVIRONMENT="not-hosted")
    evidence = tmp_path / "must-not-exist"
    result = subprocess.run(["bash", str(SCRIPT), sys.executable, str(tmp_path), str(evidence)], cwd=ROOT, env=env, capture_output=True, text=True)
    assert result.returncode == 2 and not evidence.exists()


@pytest.mark.parametrize("states,code,expected", [([None,"skipped"],0,"PASS"),(["skipped"],0,"FAIL"),([None,"failure"],0,"FAIL"),([None,"error"],1,"FAIL"),([None],2,"FAIL"),([],0,"FAIL")])
def test_native_report_does_not_count_skips_or_errors_as_pass(tmp_path, states, code, expected):
    spec = importlib.util.spec_from_file_location("native_backend_report", REPORT)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    suite = ET.Element("testsuite")
    for index, state in enumerate(states):
        node = ET.SubElement(suite, "testcase", name=f"case{index}")
        if state:
            ET.SubElement(node,state).text = "private text"
    path = tmp_path / "report.xml"; ET.ElementTree(suite).write(path)
    report = mod.summarize(path,code)
    assert report["status"] == expected and report["passed"] == states.count(None)
    assert report["skipped"] == states.count("skipped")
    assert not report["full_external_fixture_qualified"] and not report["formal_user_e2e_qualified"]
    assert "private text" not in str(report)


@pytest.mark.parametrize("workflow,mode", [("e2e-smoke","smoke"),("e2e-regression","regression")])
def test_wiremock_native_ci_preserves_selection(workflow, mode):
    doc = yaml.load((ROOT / f".github/workflows/{workflow}.yml").read_text(), Loader=yaml.BaseLoader)
    job = doc["jobs"][workflow]
    assert "services" not in job and job["runs-on"] == "ubuntu-24.04"
    assert any(step.get("run", "").endswith(" " + mode) and "run-native-backend.sh" in step.get("run", "") for step in job["steps"])
    text = SCRIPT.read_text()
    for required in ("wiremock-standalone/3.9.1/", "723a880d50d3b0a145af0df07e578c2cb85e77feb2231e6991c9a1366926912c", "sha256sum -c", "--bind-address 127.0.0.1", "tests/wiremock/mappings tests/wiremock/__files", "-m e2e_smoke -x", "-m e2e_regression", "tests/test_e2e_regression_matrix.py", "tests/test_wiremock_integration.py"):
        assert required in text
    assert "docker " not in text


@pytest.mark.parametrize("mode", ["smoke","regression"])
def test_wiremock_skips_fail_qualification(tmp_path, mode):
    spec = importlib.util.spec_from_file_location("native_backend_report", REPORT)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    path = tmp_path / "report.xml"
    path.write_text('<testsuite><testcase name="test_ok"/><testcase name="test_skip"><skipped/></testcase></testsuite>')
    assert mod.summarize(path, 0, mode)["status"] == "FAIL"


def test_failed_case_report_excludes_parameter_values_and_messages(tmp_path):
    spec = importlib.util.spec_from_file_location("native_backend_report", REPORT)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    path = tmp_path / "report.xml"
    path.write_text('<testsuite><testcase classname="tests.test_delivery" name="test_send[private-value]"><failure>private detail</failure></testcase></testsuite>')
    result = mod.summarize(path, 1)
    assert result["failed_cases"] == ["tests.test_delivery::test_send"]
    assert "private" not in str(result)
