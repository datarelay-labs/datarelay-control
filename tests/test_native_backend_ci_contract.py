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


@pytest.mark.parametrize("workflow,job,mode", [("source-adapter-e2e","source-adapter-e2e","source"),("external-runtime-e2e","external-runtime-e2e","runtime"),("backend-tests","pytest-full","full")])
def test_native_external_workflows_use_shared_fixture_runner(workflow, job, mode):
    doc = yaml.load((ROOT / f".github/workflows/{workflow}.yml").read_text(), Loader=yaml.BaseLoader)
    row = doc["jobs"][job]
    assert "services" not in row and row["runs-on"] == "ubuntu-24.04"
    assert any(step.get("run", "").strip().endswith(" " + mode) and "run-native-backend.sh" in step.get("run", "") for step in row["steps"])
    text = (ROOT / "scripts/test/native-source-fixtures.sh").read_text()
    for required in ("SHOW data_directory", "CREATE DATABASE gdc_query_fixture", "53e2a2cb16c5366ea6fbbc479c19ddb4c6a0948273e752f740fb1fbf27bb817c", "--address 127.0.0.1:59000", "native-sftp-fixture.py", "native-source-seed.py"):
        assert required in text
    subprocess.run(["bash", "-n", str(ROOT / "scripts/test/native-source-fixtures.sh")], check=True)


def test_full_report_requires_actual_external_fixture_cases(tmp_path):
    spec = importlib.util.spec_from_file_location("native_backend_report", REPORT)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    path = tmp_path / "report.xml"
    suite = ET.Element("testsuite")
    for name in ("test_source_adapter_e2e", "test_external_runtime_e2e", "test_wiremock_integration"):
        node = ET.SubElement(suite, "testcase", classname="tests." + name, name="test_ok")
    ET.ElementTree(suite).write(path)
    assert mod.summarize(path, 0, "full")["full_external_fixture_qualified"]
    ET.SubElement(node, "skipped")
    ET.ElementTree(suite).write(path)
    assert mod.summarize(path, 0, "full")["status"] == "FAIL"


def test_native_sftp_read_only_wire_protocol(tmp_path):
    import socket
    import time
    import paramiko
    root = tmp_path / "sftp"; root.mkdir(mode=0o700)
    (root / "upload").mkdir(); (root / "upload/example.csv").write_bytes(b"a,b\n1,2\n")
    (root / "upload/escape").symlink_to(tmp_path)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1",0)); port = sock.getsockname()[1]
    proc = subprocess.Popen([sys.executable, str(ROOT / "scripts/test/native-sftp-fixture.py"), str(root), "--port", str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            assert proc.poll() is None
            try:
                connection = socket.create_connection(("127.0.0.1", port), timeout=1)
                transport = paramiko.Transport(connection)
                break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.fail("native SFTP did not bind")
        with transport:
            transport.connect(username="gdc",password="devlab123")
            with paramiko.SFTPClient.from_transport(transport) as sftp:
                assert sftp.listdir("upload") == ["example.csv"]
                assert sftp.stat("/upload/example.csv").st_size == 8
                with sftp.open("upload/example.csv", "rb") as file:
                    assert file.read() == b"a,b\n1,2\n"
                for name in ("upload/new.csv", "upload/example.csv"):
                    with pytest.raises(OSError):
                        sftp.open(name,"wb")
                with pytest.raises(OSError):
                    sftp.stat("../outside")
                with pytest.raises(OSError):
                    sftp.stat("upload/escape")
    finally:
        proc.terminate(); proc.wait(timeout=10)


def test_legacy_container_checks_require_explicit_manual_approval():
    doc = yaml.load((ROOT / ".github/workflows/docker-validate.yml").read_text(), Loader=yaml.BaseLoader)
    flag = doc["on"]["workflow_dispatch"]["inputs"]["owner_approved_container_validation"]
    assert flag["type"] == "boolean" and flag["default"] == "false"
    for name in ("compose-config", "dataplane-image-build"):
        assert doc["jobs"][name]["if"] == "github.event_name == 'workflow_dispatch' && inputs.owner_approved_container_validation == true"
    for name in ("shellcheck-release", "lightweight-secret-scan"):
        assert "if" not in doc["jobs"][name]
    assert "pull_request" in doc["on"] and "push" in doc["on"]
    backend = yaml.load((ROOT / ".github/workflows/backend-tests.yml").read_text(), Loader=yaml.BaseLoader)
    assert {"pytest-full", "migration-validation"} <= set(backend["jobs"])
    assert "test-and-build" in yaml.load((ROOT / ".github/workflows/frontend-tests.yml").read_text(), Loader=yaml.BaseLoader)["jobs"]
    assert "release-gate-unit" in yaml.load((ROOT / ".github/workflows/oss-v1-release-validation.yml").read_text(), Loader=yaml.BaseLoader)["jobs"]


def test_native_runner_preserves_existing_test_mode_and_visible_seed_admission():
    text = SCRIPT.read_text()
    assert "PORT=55441" in text
    assert "umask 077" in text and 'mkdir -m 700 -- "$EVIDENCE"' in text
    assert '(umask 022; "$PY" -m pytest' in text
    assert 'sport = :$PORT' in text
    # The seed guard itself is unchanged: use its existing allowed test port.
    seed = (ROOT / "app/dev_validation_lab/visible_e2e_seed.py").read_text()
    assert "if port not in (5432, 55432, 55441, 55442):" in seed
    assert "55796" not in text


def test_native_report_records_actual_checkout_not_displayed_pr_head(tmp_path):
    import json
    path = tmp_path / "report.xml"
    path.write_text('<testsuite><testcase name="test_ok"/></testsuite>')
    args = [sys.executable, str(REPORT), str(path), "0", "focused"]
    checkout, tree = "a" * 40, "b" * 40
    result = subprocess.run([*args, checkout, tree], capture_output=True, text=True, check=True)
    report = json.loads(result.stdout)
    assert report["checkout_sha"] == checkout and report["checkout_tree"] == tree
    assert report["status"] == "PASS"
    for identity in ([], [checkout, "invalid"], ["private-value", tree]):
        result = subprocess.run([*args, *identity], capture_output=True, text=True)
        assert result.returncode != 0 and not result.stdout
        assert "private-value" not in result.stderr
    text = SCRIPT.read_text()
    assert 'CHECKOUT_SHA="$(git rev-parse HEAD)"' in text
    assert "git rev-parse 'HEAD^{tree}'" in text
    assert '"$CHECKOUT_SHA" == "$ADMITTED_SHA"' in text
    assert 'ci) ADMITTED_SHA="${GITHUB_SHA:-}"' in text
    assert '"$MODE" "$CHECKOUT_SHA" "$CHECKOUT_TREE"' in text
