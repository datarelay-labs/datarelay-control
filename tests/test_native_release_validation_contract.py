"""Native release wiring, exact-context admission and strict smoke contracts.

No release dispatch, package setup, database, live product or real network.
"""
from __future__ import annotations
import importlib.util
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts/test/run-native-release-validation.sh"
CONTEXT = ROOT / "scripts/test/native-release-context.sh"
SMOKE = ROOT / "scripts/native-install/public-smoke.py"
SHA = "a" * 40
ARTIFACT = "b" * 64
DIGEST = "c" * 64


def load_smoke():
    spec = importlib.util.spec_from_file_location("native_public_smoke", SMOKE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_native_release_profile_keeps_all_gates_and_no_legacy_execution():
    profile = yaml.safe_load((ROOT / ".engineering/release.yaml").read_text())
    base = "bash scripts/test/run-native-release-validation.sh "
    assert profile["setup_command"] == base + "setup"
    assert base + "full" in profile["qualification_command"]
    assert "--noconftest" in profile["qualification_command"]
    assert "tests/test_native_release_validation_contract.py" in profile["qualification_command"]
    assert profile["operational_e2e_command"] == base + "regression"
    assert profile["public_smoke_command"] == base + "public-smoke"
    for key in ("exact_head_required", "artifact_hash_required", "provenance_required", "operational_e2e_required", "public_smoke_required", "human_equivalent_user_tests_required"):
        assert profile[key] is True
    assert profile["full_e2e_passes"] == 2
    for command in (profile["setup_command"], profile["qualification_command"], profile["operational_e2e_command"], profile["public_smoke_command"]):
        assert "docker" not in command and "run-backend-full.sh" not in command and "run-full-regression.sh" not in command
    tests = {row["id"]: row for row in yaml.safe_load((ROOT / ".engineering/tests.yaml").read_text())["scenarios"]}
    for id, mode in (("RUNTIME-E2E-SMOKE", "smoke"), ("BACKEND-FULL-RC", "full"), ("E2E-FULL-REGRESSION", "regression")):
        assert tests[id]["command"] == base + mode
        assert tests[id]["release_gate"] is True and tests[id]["triggers"] == ["rc", "release"]
    for path in (WRAPPER, CONTEXT):
        subprocess.run(["bash", "-n", str(path)], check=True)


def test_native_release_context_requires_exact_separately_checked_out_candidate(tmp_path):
    repo = tmp_path / "candidate"; repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()
    git("init", "-q"); git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "fixture")
    actual = git("rev-parse", "HEAD")
    env = dict(os.environ, RUNNER_ENVIRONMENT="github-hosted", GITHUB_REPOSITORY="datarelay-labs/datarelay-control",
        GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_WORKFLOW="Engineering Release Contract",
        AUTHORIZED_EXECUTION_CONTEXT="github-hosted", RELEASE_PROFILE=".engineering/release.yaml", RELEASE_PHASE="qualify",
        EXPECTED_SHA=actual, GITHUB_SHA="f"*40, GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1",
        CANDIDATE_ROOT=str(repo), GITHUB_WORKSPACE=str(tmp_path), RUNNER_TEMP=str(tmp_path))
    command = ["bash", "-c", 'ROOT="$1"; source "$2"; native_release_context qualify', "fixture", str(repo), str(CONTEXT)]
    def run(**changes):
        return subprocess.run(command, env={**env, **changes}, capture_output=True, text=True)
    # The dispatch commit differs; only the exact trusted checkout qualifies.
    assert run().returncode == 0
    for changes in ({"EXPECTED_SHA": SHA}, {"RELEASE_PHASE":"post-release"}, {"RUNNER_ENVIRONMENT":"self-hosted"},
                    {"AUTHORIZED_EXECUTION_CONTEXT":"protected-production"}, {"GITHUB_WORKFLOW":"other"},
                    {"GITHUB_EVENT_NAME":"pull_request"}, {"CANDIDATE_ROOT":str(tmp_path)}):
        assert run(**changes).returncode != 0
    (repo / "dirty").write_text("fixture")
    assert run().returncode != 0


def test_release_wrapper_refuses_unadmitted_context_before_setup():
    env = dict(os.environ, RUNNER_ENVIRONMENT="not-hosted")
    for mode in ("setup", "full", "smoke", "regression", "public-smoke"):
        result = subprocess.run(["bash", str(WRAPPER), mode], env=env, capture_output=True, text=True, timeout=5)
        assert result.returncode == 2
    text = WRAPPER.read_text()
    assert "NATIVE_PUBLIC_SMOKE=NOT_QUALIFIED" in text and "exit 3" in text
    assert "docker " not in text
    assert 'exec python3 "$ROOT/scripts/native-install/public-smoke.py"' in text
    assert '"$(id -u)" != 0' in text
    post = text[text.index("    public-smoke)"):text.index("    *) exit 2;;")]
    assert "sudo" not in post and "apt-get" not in post


def smoke_fixture(tmp_path):
    (tmp_path / "sbom").mkdir()
    inventory = dict(test_only=False, private_fixture_admitted=False, component_inventory_qualified=True,
        python_lock_coverage=True, unknown_python_licenses=[], unknown_npm_licenses=[])
    identity = dict(git_sha=SHA, git_dirty=False, route_processing_canonical=True, source_digest=DIGEST)
    report = tmp_path / "sbom/component-inventory-validation.json"
    baked = tmp_path / "BUILD_IDENTITY.json"
    report.write_text(json.dumps(inventory)); baked.write_text(json.dumps(identity))
    doc = dict(artifact_sha256=ARTIFACT, publisher_key_ref="fixture.test.publisher", release_ref="control.native.test")
    return report, baked, inventory, identity, doc


def test_strict_smoke_refuses_fixture_unknown_inventory_and_wrong_build(tmp_path):
    module = load_smoke(); report, baked, inventory, identity, doc = smoke_fixture(tmp_path)
    assert module.strict_identity(tmp_path, doc, SHA, ARTIFACT) == DIGEST
    for changed in ({"publisher_key_ref":"datarelay.fixture"}, {"release_ref":"control.fixture.noble.1"},
                    {"runtime_profile":"mcp"}, {"artifact_sha256":"f"*64}):
        with pytest.raises(ValueError): module.strict_identity(tmp_path, {**doc, **changed}, SHA, ARTIFACT)
    for changed in ({"test_only":True}, {"private_fixture_admitted":True}, {"component_inventory_qualified":False},
                    {"python_lock_coverage":False}, {"unknown_python_licenses":["missing"]}):
        report.write_text(json.dumps({**inventory, **changed}))
        with pytest.raises(ValueError): module.strict_identity(tmp_path, doc, SHA, ARTIFACT)
    report.write_text(json.dumps(inventory))
    for changed in ({"git_dirty":True}, {"git_sha":"f"*40}, {"source_digest":"bad"}, {"route_processing_canonical":False}):
        baked.write_text(json.dumps({**identity, **changed}))
        with pytest.raises(ValueError): module.strict_identity(tmp_path, doc, SHA, ARTIFACT)
    report.unlink()
    with pytest.raises(OSError): module.strict_identity(tmp_path, doc, SHA, ARTIFACT)


def test_smoke_observes_only_admitted_status_and_tls_health(tmp_path):
    module = load_smoke(); _, _, _, identity, doc = smoke_fixture(tmp_path)
    seen = []
    ready = dict(status="ok", route_processing_enabled=True, build_identity={**identity,
        "identity_file_present":True, "live_source_digest":DIGEST})
    class Connection:
        def request(self, verb, path):
            assert verb == "GET"; self.path = path; seen.append(path)
        def getresponse(self):
            body = {"status":"ok"} if self.path == "/health/live" else ready
            return SimpleNamespace(status=200, read=lambda size:json.dumps(body).encode())
        def close(self): pass
    def dispatch(args, original, active, target):
        assert active is target is None; seen.append("status")
        return 0, dict(status="ALREADY_INSTALLED", changed=False)
    host = SimpleNamespace(ROOT=tmp_path, STATE=tmp_path, original_install_plan=lambda *_:dict(https_port=443, server_name="localhost"),
        nginx=SimpleNamespace(local_https_connection=lambda **kwargs:("localhost",Connection)))
    operator = SimpleNamespace(verify_bundle=lambda *args:(tmp_path,doc,None,None), dispatch=dispatch, host=host)
    result = module.observe(operator, SimpleNamespace(bundle=tmp_path), SHA, ARTIFACT, tmp_path)
    assert result["status"] == "PASS" and not result["release_authorized"] and not result["formal_user_e2e_qualified"]
    assert seen == ["status","/health/live","/health/ready","/health","status"]
    ready["build_identity"]["live_source_digest"] = "f"*64
    with pytest.raises(ValueError): module.observe(operator, SimpleNamespace(bundle=tmp_path), SHA, ARTIFACT, tmp_path)
    operator.dispatch = lambda *_:(6,dict(status="RECOVERY_REQUIRED", changed=False))
    seen.clear()
    with pytest.raises(ValueError): module.observe(operator, SimpleNamespace(bundle=tmp_path), SHA, ARTIFACT, tmp_path)
    assert not seen


def test_verified_fixture_signature_does_not_qualify_public_smoke(tmp_path):
    from tests.test_native_bundle_contract import _signed_native_fixture, _native_verify_cli
    module = load_smoke()
    fixture = _signed_native_fixture(tmp_path)
    verified = tmp_path / "verified"
    result = _native_verify_cli(fixture, verified)
    assert result.returncode == 0, result.stderr
    identity = json.loads((verified / "BUILD_IDENTITY.json").read_text())
    with pytest.raises(ValueError, match="fixture publisher"):
        module.strict_identity(verified, fixture[7], identity["git_sha"], fixture[7]["artifact_sha256"])


def test_smoke_binds_original_and_active_upgrade_artifact(tmp_path):
    module = load_smoke()
    original, active = tmp_path / "original-input", tmp_path / "active-input"
    original.mkdir(); active.mkdir()
    _, _, _, _, original_doc = smoke_fixture(original)
    _, _, _, identity, active_doc = smoke_fixture(active)
    original_doc["artifact_sha256"] = "f" * 64
    expected = {"status":"ok", "route_processing_enabled":True, "build_identity":{**identity,
        "identity_file_present":True,"live_source_digest":DIGEST}}
    class Connection:
        def request(self, verb, path):
            assert verb == "GET"; self.path = path
        def getresponse(self):
            data = {"status":"ok"} if self.path == "/health/live" else expected
            return SimpleNamespace(status=200, read=lambda _:json.dumps(data).encode())
        def close(self): pass
    bundles = {original:(original,original_doc,None,None),active:(active,active_doc,None,None)}
    seen=[]
    def status(args, before, after, target):
        assert before == bundles[original] and after == bundles[active] and target is None
        seen.append("status")
        return 0,dict(status="ALREADY_INSTALLED",changed=False)
    host=SimpleNamespace(ROOT=tmp_path,STATE=tmp_path,original_install_plan=lambda *_:dict(https_port=443,server_name="localhost"),
        nginx=SimpleNamespace(local_https_connection=lambda **kwargs:("localhost",Connection)))
    operator=SimpleNamespace(verify_bundle=lambda path,*_:bundles[path],dispatch=status,host=host)
    args=SimpleNamespace(bundle=original,active_bundle=active)
    assert module.observe(operator,args,SHA,ARTIFACT,tmp_path)["artifact_sha256"] == ARTIFACT
    assert seen == ["status","status"]
    seen.clear()
    with pytest.raises(ValueError,match="artifact digest differs"):
        module.observe(operator,args,SHA,original_doc["artifact_sha256"],tmp_path)
    assert not seen
    original_doc["publisher_key_ref"] = "datarelay.fixture"
    with pytest.raises(ValueError,match="fixture publisher"):
        module.observe(operator,args,SHA,ARTIFACT,tmp_path)
    assert not seen
