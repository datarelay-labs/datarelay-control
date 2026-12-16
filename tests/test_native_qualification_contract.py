"""Qualification pipeline contracts; test artifacts and private files only."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/"e2e/native-install"))
import qualification_artifacts as qa

CONTEXT = {"commit": "a"*40, "run_id": "42", "attempt": "1"}


@pytest.fixture
def unsigned(tmp_path):
    base = tmp_path/"unsigned"
    for version in qa.VERSIONS:
        directory = base/version
        directory.mkdir(parents=True)
        name = f"datarelay-control-native-{version}-noble-amd64.tar.gz"
        archive = directory/name
        archive.write_bytes(("test only "+version).encode())
        archive.with_name(name+".sha256").write_text(qa.digest(archive)+"  "+name+"\n")
    return base


@pytest.mark.parametrize("case", ["valid","different-head","different-run","different-attempt",
    "changed-proof","changed-pin","changed-archive","changed-signature","extra-file","symlink-proof"])
def test_run_local_signing_and_artifact_binding(tmp_path, unsigned, case):
    output = tmp_path/"signed"
    row = qa.sign(unsigned, output, "20261215T000000Z", CONTEXT)
    proof = qa.digest(output/"qualification.json")
    pin = row["public_key_sha256"]
    context = dict(CONTEXT)
    if case=="different-head":
        context["commit"]="b"*40
    if case=="different-run":
        context["run_id"]="43"
    if case=="different-attempt":
        context["attempt"]="2"
    if case=="changed-proof":
        proof="c"*64
    if case=="changed-pin":
        pin="c"*64
    if case=="changed-archive":
        next((output/qa.VERSIONS[0]).glob("*.tar.gz")).write_bytes(b"changed")
    if case=="changed-signature":
        next((output/qa.VERSIONS[0]).glob("*.sig")).write_bytes(b"changed")
    if case=="extra-file":
        (output/"unexpected.txt").write_text("fixture")
    if case=="symlink-proof":
        original = output/"qualification.json"
        moved = tmp_path/"moved.json"
        original.rename(moved)
        original.symlink_to(moved)
    if case=="valid":
        assert qa.verify(output,context,expected_proof=proof,expected_pin=pin)==row
        assert row["scope"]=="test-only-not-release" and row["publisher"]=="datarelay.fixture"
        assert set(row["bundles"])==set(qa.VERSIONS)
        assert {p.name for p in output.glob("*.pem")}=={"test-public.pem"}
        assert b"PRIVATE KEY" not in (output/"test-public.pem").read_bytes()
    else:
        with pytest.raises((ValueError, subprocess.CalledProcessError)):
            qa.verify(output,context,expected_proof=proof,expected_pin=pin)


def test_bad_unsigned_checksum_refused(tmp_path,unsigned):
    next((unsigned/qa.VERSIONS[0]).glob("*.sha256")).write_text("invalid")
    with pytest.raises(ValueError,match="digest mismatch"):
        qa.sign(unsigned,tmp_path/"signed","20261215T000000Z",CONTEXT)


@pytest.mark.parametrize("name,value",[("RUNNER_ENVIRONMENT","self-hosted"),("GITHUB_REPOSITORY","other/repo"),
    ("GITHUB_SHA","main"),("GITHUB_RUN_ID",""),("GITHUB_RUN_ATTEMPT","")])
def test_context_guard(monkeypatch,name,value):
    for k,v in {"RUNNER_ENVIRONMENT":"github-hosted","GITHUB_REPOSITORY":"datarelay-labs/datarelay-control",
                "GITHUB_SHA":CONTEXT["commit"],"GITHUB_RUN_ID":CONTEXT["run_id"],
                "GITHUB_RUN_ATTEMPT":CONTEXT["attempt"]}.items():
        monkeypatch.setenv(k,v)
    assert qa.identity()==CONTEXT
    monkeypatch.setenv(name,value)
    with pytest.raises(ValueError,match="bound hosted CI run"):
        qa.identity()


def test_workflow_is_private_hosted_qualification_not_release():
    path=ROOT/".github/workflows/native-install.yml"
    # BaseLoader avoids YAML 1.1's boolean interpretation of "on".
    doc=yaml.load(path.read_text(),Loader=yaml.BaseLoader)
    assert doc["permissions"]=={"contents":"read"}
    assert set(doc["on"])=={"push","workflow_dispatch"}
    assert doc["on"]["push"]["branches"]==["feat/control-native-install-20261212"]
    assert set(doc["jobs"])=={"contract","alongside-initial"}
    for job in doc["jobs"].values():
        assert job["runs-on"]=="ubuntu-24.04"
        assert job["steps"][0]["with"]["persist-credentials"]=="false"
    job=doc["jobs"]["alongside-initial"]
    assert job["needs"]=="contract"
    assert not any("upload-artifact" in s.get("uses","") or "download-artifact" in s.get("uses","")
                   for j in doc["jobs"].values() for s in j["steps"])
    assert not any("cache" in s.get("with",{}) for s in job["steps"] if "setup-node" in s.get("uses",""))
    native=next(s for s in job["steps"] if "setup-native-toolchain" in s.get("uses",""))
    assert native["with"]["save-cache"]=="false"
    token_steps=[s for s in job["steps"] if "secrets." in json.dumps(s)]
    assert len(token_steps)==1 and token_steps[0]["name"]=="Build exact-commit frontend"
    installed=next(s for s in job["steps"] if s.get("name","").startswith("Run actual initial"))
    assert installed["env"]=={"EXPECTED_PROOF":"${{ steps.proof.outputs.proof }}",
                              "EXPECTED_PIN":"${{ steps.proof.outputs.pin }}"}
    assert "secrets." not in json.dumps(installed)
    script=(ROOT/"e2e/native-install/qualify_initial.py").read_text()
    assert '"complete_lifecycle_qualified": False' in script
    assert "expected_proof=expected_proof, expected_pin=expected_pin" in script
    assert "operator.main" in script
    assert "effect_contract=True" in script
    # The actual public effect gate must remain closed.
    assert "return _run(argv, effect_contract=False)" in (ROOT/"scripts/native-install/lib/operator-cli.py").read_text()
    project=yaml.safe_load((ROOT/".engineering/project.yaml").read_text())
    assert str(path.relative_to(ROOT)) in project["engineering_system"]["native_ci_workflows"]

def test_alongside_cluster_snapshot_ignores_only_product_and_column_padding():
    from qualify_initial import preexisting_clusters
    before = "16 main 5432 online postgres /var/lib/postgresql/16/main /var/log/postgresql/postgresql-16-main.log"
    after = "16 main      5432 online postgres /var/lib/postgresql/16/main /var/log/postgresql/postgresql-16-main.log\n" \
            "16 drcontrol 55433 online postgres /var/lib/postgresql/16/drcontrol /var/log/postgresql/postgresql-16-drcontrol.log"
    assert preexisting_clusters(before)==preexisting_clusters(after)
    assert preexisting_clusters(before)!=preexisting_clusters(after.replace("5432 online","5432 down",1))
    assert preexisting_clusters(before)!=preexisting_clusters(after+"\n15 other 5433 online postgres /data/other /logs/other")
