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

@pytest.mark.parametrize("case",["success","wrong-status","nonzero","invalid-json","refused"])
def test_operator_evidence_gate(capsys,case):
    from qualify_initial import operator_call
    class Operator:
        def _run(self,argv,*,effect_contract):
            assert effect_contract and argv[0]=="fixture"
            if case=="refused":
                print("private diagnostic",file=sys.stderr)
                raise SystemExit(6)
            print("private diagnostic",file=sys.stderr)
            print("not json" if case=="invalid-json" else json.dumps({"status":"WRONG" if case=="wrong-status" else "SUCCESS"}))
            return 6 if case=="nonzero" else 0
    if case=="success":
        assert operator_call(Operator(),["--bundle","fixture"],"fixture",effect=True)=={"status":"SUCCESS"}
    else:
        with pytest.raises(RuntimeError):
            operator_call(Operator(),["--bundle","fixture"],"fixture",effect=True)
    assert capsys.readouterr()==("","")


@pytest.mark.parametrize("failure",[None,"upgrade-stage","upgrade-n-1","rollback","backup-restore"])
def test_transition_harness_requires_data_and_alongside_readback(tmp_path,monkeypatch,failure):
    from types import SimpleNamespace
    import re
    import qualify_transitions as qt
    root=tmp_path/"product"
    root.mkdir()
    monkeypatch.setattr(qt,"ROOT",root)
    current=root/"current"
    current.symlink_to("releases/"+qa.VERSIONS[0])
    state={"marker":None}
    calls=[]
    recorded=[]
    def switch(version):
        current.unlink()
        current.symlink_to("releases/"+version)
    def probe(operator,op):
        if op=="create":
            state["marker"]="initial"
        elif op=="read":
            return state["marker"]
        else:
            state["marker"]=op
    def call(operator,base,op,*options,effect=False,expected="SUCCESS"):
        calls.append(op)
        if op=="backup":
            assert "--with-config" in options
            return {"archive":{"dump":{"name":"gdc-postgres-20261217T000000Z.dump","sha256":"a"*64},"version":qa.VERSIONS[0],"config":{},"revision":"head"}}
        if op=="upgrade-stage":
            if failure=="upgrade-stage":
                state["marker"]="unexpected"
            return {"candidate":{"version":qa.VERSIONS[1]},"package_actions":[]}
        if op=="upgrade":
            switch(qa.VERSIONS[1])
            if failure=="upgrade-n-1":
                state["marker"]="lost"
        if op=="rollback-plan":
            return {"source":{"version":qa.VERSIONS[1]},"target":{"version":qa.VERSIONS[0]},"rollback_plan_sha256":"b"*64}
        if op=="rollback":
            assert "--writers-quiesced" in options and "b"*64 in options
            switch(qa.VERSIONS[0])
            if failure!="rollback":
                state["marker"]="pre-upgrade"
        if op=="restore":
            assert "gdc-postgres-20261217T000000Z.dump" in options
            if failure!="backup-restore":
                state["marker"]="initial"
            return {"revision":"head","pre_restore":"another.dump"}
        return {"status":expected}
    monkeypatch.setattr(qt,"operator_call",call)
    monkeypatch.setattr(qt,"product_probe",probe)
    monkeypatch.setattr(qt,"fixture_snapshot",lambda:{"fixture":"unchanged"})
    monkeypatch.setattr(qt,"secret_fingerprints",lambda:["config","cert","key"])
    operator=SimpleNamespace(host=SimpleNamespace(backup=SimpleNamespace(DUMP=re.compile(r"gdc-postgres-.*\.dump"))))
    def execute():
        qt.qualify_transitions(operator,[],tmp_path,{"fixture":"unchanged"},lambda name,**evidence:recorded.append(name))
    expected=["online-backup","upgrade-stage","upgrade-n-1","rollback","backup-restore"]
    if failure:
        with pytest.raises(RuntimeError,match="data marker differs"):
            execute()
        assert recorded==expected[:expected.index(failure)]
    else:
        execute()
        assert recorded==expected
        assert calls==["backup","upgrade-stage","status","upgrade","status","rollback-plan","rollback","status","restore","status"]

@pytest.mark.parametrize("failure",[None,"keep-data-uninstall","retained-reinstall","uninstall-purge"])
def test_removal_harness_requires_independent_postconditions(tmp_path,monkeypatch,failure):
    import qualify_removal as qr
    root=tmp_path/"product"
    root.mkdir()
    evidence=tmp_path/".product-uninstall"
    monkeypatch.setattr(qr,"ROOT",root)
    monkeypatch.setattr(qr,"EVIDENCE",evidence)
    for name in ("ETC","STATE","LOG","RUNTIME","PGDATA","PGCONF"):
        path=tmp_path/name.lower()
        path.mkdir()
        monkeypatch.setattr(qr,name,path)
    marker={"value":"initial"}
    db={"system_identifier":"1234","database_oid":42,"data_directory":str(qr.PGDATA),"port":55433}
    account={"present":True}
    recorded=[]
    calls=[]
    def lookup(name):
        if not account["present"]:
            raise KeyError(name)
        return name
    monkeypatch.setattr(qr.pwd,"getpwnam",lookup)
    monkeypatch.setattr(qr.grp,"getgrnam",lookup)
    monkeypatch.setattr(qr,"assert_removed_runtime",lambda:None)
    monkeypatch.setattr(qr,"marker_without_runtime",lambda *a:marker["value"])
    monkeypatch.setattr(qr,"product_probe",lambda *a:marker["value"])
    monkeypatch.setattr(qr,"cluster_binding",lambda *a:dict(db))
    monkeypatch.setattr(qr,"account_binding",lambda:(123,123,123))
    monkeypatch.setattr(qr,"backup_binding",lambda:{"fixture":"archive"})
    monkeypatch.setattr(qr,"package_binding",lambda:("dpkg","apt"))
    monkeypatch.setattr(qr,"secret_fingerprints",lambda:["config","cert","key"])
    independent={"value":"unchanged"}
    monkeypatch.setattr(qr,"fixture_snapshot",lambda:dict(independent))
    stage_hash="a"*64
    purge_hash="b"*64
    uninstall_hash="c"*64
    old_archive=tmp_path/(evidence.name+"-reinstalled-"+stage_hash)
    purge_archive=tmp_path/(evidence.name+"-purged-"+purge_hash)
    def call(operator,base,op,*options,effect=False,expected="SUCCESS"):
        calls.append(op)
        if op=="uninstall-plan":
            return {"mode":"dedicated","active_version":qa.VERSIONS[0],"keep_database":True,
                "keep_os_packages":True,"keep_service_account":True,"purge":False,"uninstall_plan_sha256":"d"*64}
        if op=="uninstall":
            assert "--confirm" in options and "UNINSTALL" in options
            evidence.mkdir()
            root.rmdir()
            if failure=="keep-data-uninstall":
                marker["value"]="lost"
            return {"receipt_sha256":uninstall_hash}
        if op=="uninstall-status":
            return {"receipt_sha256":uninstall_hash,"phase":"COMPLETE"}
        if op=="retained-reinstall-plan":
            return {"database_identity":{"mode":"dedicated",**db},"uninstall_receipt_sha256":uninstall_hash,
                "no_fresh_database":True,"no_seed":True,"no_secret_rotation":True,"execution_authorized":False,
                "reinstall_plan_sha256":"e"*64}
        if op=="retained-reinstall-stage":
            root.mkdir()
            return {"receipt_sha256":stage_hash,"activation_authorized":False}
        if op=="retained-reinstall-activate":
            assert stage_hash in options
            evidence.rename(old_archive)
            if failure=="retained-reinstall":
                db["database_oid"]=43
            return {"database_reused":True,"archive":str(old_archive)}
        if op=="purge-plan":
            return {"mode":"dedicated","hostname":qr.socket.gethostname(),"purge_plan_sha256":"f"*64}
        if op=="purge":
            assert qr.socket.gethostname() in options and "f"*64 in options
            for path in (qr.ETC,qr.STATE,qr.LOG,qr.RUNTIME,qr.PGDATA,qr.PGCONF):
                path.rmdir()
            account["present"]=False
            if failure=="uninstall-purge":
                independent["value"]="changed"
            return {"receipt_sha256":purge_hash,"os_packages_retained":True,"external_database_retained":False}
        if op=="archive-purge":
            assert purge_hash in options
            evidence.rename(purge_archive)
            return {"archive":str(purge_archive)}
        return {"status":expected}
    monkeypatch.setattr(qr,"operator_call",call)
    expected=["keep-data-uninstall","retained-reinstall","uninstall-purge"]
    def execute():
        qr.qualify_removal(None,[],{"value":"unchanged"},lambda name,**kw:recorded.append(name))
    if failure:
        with pytest.raises(RuntimeError):
            execute()
        assert recorded==expected[:expected.index(failure)]
    else:
        execute()
        assert recorded==expected and old_archive.is_dir() and purge_archive.is_dir()
        assert calls.count("uninstall")==2 and calls.count("purge")==1

def test_dataplane_metadata_binds_existing_control_license():
    import tomllib
    path=ROOT/"native/crates/drc-py/pyproject.toml"
    project=tomllib.loads(path.read_text())["project"]
    license_path=(path.parent/project["license"]["file"]).resolve()
    assert license_path==ROOT/"LICENSE"
    assert license_path.read_text().startswith("Data Relay Source Available License 1.0\n")
    builder=(ROOT/"e2e/native-install/build-test-bundles.sh").read_text()
    assert 'metadata("datarelay-dataplane").get("License")' in builder
    assert 'datarelay_dataplane._native.__file__' in builder
