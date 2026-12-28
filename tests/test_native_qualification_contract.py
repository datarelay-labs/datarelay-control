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
    assert set(doc["jobs"])=={"contract","pg-nonsuperuser","alongside-initial"}
    assert " ".join(doc["jobs"]["contract"]["if"].split()) == (
        "github.repository == 'datarelay-labs/datarelay-control' && "
        "(github.ref == 'refs/heads/feat/control-native-install-20261212' || "
        "(github.event_name == 'workflow_dispatch' && "
        "github.ref == 'refs/heads/integration/control-native-mcp-rust-20261217'))"
    )
    assert doc["jobs"]["pg-nonsuperuser"]["needs"]=="contract"
    assert "build-test-bundles" not in json.dumps(doc["jobs"]["pg-nonsuperuser"])
    assert doc["on"]["workflow_dispatch"]["inputs"]["scenario"]["options"]==["alongside","fresh","external-db","offline","pre-migration-failure","migration-failure","functional-attach","network-apply","browser-preflight","native-soak","mcp-product"]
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
                              "EXPECTED_PIN":"${{ steps.proof.outputs.pin }}",
                              "QUALIFICATION_SCENARIO":"${{ inputs.scenario || 'alongside' }}"}
    assert "secrets." not in json.dumps(installed)
    script=(ROOT/"e2e/native-install/qualify_initial.py").read_text()
    assert '"complete_lifecycle_qualified": False' in script
    assert "expected_proof=expected_proof, expected_pin=expected_pin" in script
    assert 'public_cli("operator.sh"' in script
    assert 'public_cli("install.sh"' in script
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
        if op=="retained-reinstall-status":
            return {"receipt_sha256":stage_hash,"activation_authorized":False,"phase":"STAGED"}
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
        if op=="purge-status":
            return {"receipt_sha256":purge_hash,"historical":True,"os_packages_retained":True,
                    "external_database_retained":False}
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
        assert calls.index("retained-reinstall-stage") < calls.index("retained-reinstall-status") < calls.index("retained-reinstall-activate")
        assert calls.index("purge") < calls.index("purge-status") < calls.index("archive-purge")

def test_dataplane_metadata_binds_existing_control_license():
    import tomllib
    path=ROOT/"native/crates/drc-py/pyproject.toml"
    project=tomllib.loads(path.read_text())["project"]
    assert project["license"]=="LicenseRef-DataRelay-Source-Available-1.0"
    assert project["license-files"]==["LICENSE"]
    license_path=(path.parent/project["license-files"][0]).resolve()
    assert license_path==path.parent/"LICENSE"
    assert license_path.read_bytes()==(ROOT/"LICENSE").read_bytes()
    assert license_path.read_text().startswith("Data Relay Source Available License 1.0\n")
    builder=(ROOT/"e2e/native-install/build-test-bundles.sh").read_text()
    assert "verify_control_wheel.py" in builder
    assert 'datarelay_dataplane._native.__file__' in builder

@pytest.mark.parametrize("case",["exact","foreign","install","configure","duplicate"])
def test_fresh_fixture_simulation_refuses_unrelated_effects(case):
    from qualify_modes import fresh_removals
    lines="Purg postgresql-16 [16.1]\nPurg nginx:amd64 [1.24]"
    if case=="foreign": lines+="\nRemv unrelated [1]"
    if case=="install": lines+="\nInst unrelated (1)"
    if case=="configure": lines+="\nConf unrelated (1)"
    if case=="duplicate": lines+="\nPurg nginx [1]"
    if case=="exact":
        assert fresh_removals(lines)=={"postgresql-16","nginx"}
    else:
        with pytest.raises(RuntimeError):
            fresh_removals(lines)


@pytest.mark.parametrize("case",["success","missing-package","extra-cluster"])
def test_fresh_qualification_requires_actual_server_install_and_no_main(monkeypatch,case):
    import qualify_modes as q
    calls=[]
    records=[]
    monkeypatch.setattr(q,"prepare_fresh",lambda:calls.append("fixture"))
    packages=[{"package":"postgresql-16"},{"package":"nginx"}]
    if case=="missing-package": packages.pop()
    monkeypatch.setattr(q,"plan_install",lambda *a:({"packages":packages},"a"*64))
    monkeypatch.setattr(q,"install_and_admit",lambda *a:calls.append("install"))
    rows="16 drcontrol 55433 online postgres /var/lib/postgresql/16/drcontrol /log"
    if case=="extra-cluster": rows+="\n16 main 5432 online postgres /var/lib/postgresql/16/main /log"
    monkeypatch.setattr(q,"checked",lambda *a,**kw:rows)
    def execute():
        q.qualify_fresh(None,[],lambda name,**kw:records.append(name))
    if case=="success":
        execute()
        assert calls==["fixture","install"] and records==["fresh-install"]
    else:
        with pytest.raises(RuntimeError): execute()
        assert not records


@pytest.mark.parametrize("case",["success","dedicated-created","uninstall-drift","purge-drift","handoff-drift"])
def test_external_qualification_preserves_dba_resources(monkeypatch,tmp_path,case):
    from contextlib import contextmanager
    from types import SimpleNamespace
    import qualify_modes as q
    @contextmanager
    def fixture():
        yield tmp_path/"database-url"
    monkeypatch.setattr(q,"external_fixture",fixture)
    monkeypatch.setattr(q,"fixture_snapshot",lambda:{"independent":True})
    monkeypatch.setattr(q,"package_binding",lambda:("dpkg","apt"))
    monkeypatch.setattr(q,"plan_install",lambda *a:({"packages":[]},"a"*64))
    monkeypatch.setattr(q,"install_and_admit",lambda *a:None)
    monkeypatch.setattr(q,"assert_removed_runtime",lambda:None)
    monkeypatch.setattr(q,"main_sql",lambda *a:None)
    monkeypatch.setattr(q,"checked",lambda *a,**kw:"16 drcontrol 55433 online" if case=="dedicated-created" else "16 main 5432 online")
    state={"restricted":True,"extension":True,"revision":"head","marker":"retained","database_oid":42}
    monkeypatch.setattr(q,"external_identity",lambda:dict(state))
    calls=[]
    records=[]
    def call(operator,base,op,*opts,effect=False,expected="SUCCESS"):
        calls.append(op)
        assert "--database-url-file" in base
        if op=="uninstall-plan":
            return {"mode":"external","keep_database":True,"uninstall_plan_sha256":"b"*64}
        if op=="uninstall" and case=="uninstall-drift":
            state["marker"]="lost"
        if op=="purge-plan":
            return {"cluster":None,"external_dba":{"database":"other" if case=="handoff-drift" else q.EXTERNAL_DB,
                     "role":q.EXTERNAL_ROLE,"dba_only":True},"purge_plan_sha256":"c"*64}
        if op=="purge":
            if case=="purge-drift": state["database_oid"]=43
            return {"external_database_retained":True,"os_packages_retained":True}
        return {"status":expected}
    monkeypatch.setattr(q,"operator_call",call)
    operator=SimpleNamespace(host=SimpleNamespace(packages=SimpleNamespace(planner=SimpleNamespace(validate_mode_actions=lambda *a:None))))
    def execute():
        q.qualify_external(operator,[],lambda name,**kw:records.append(name))
    expected=["external-db-install","external-db-uninstall","external-db-purge"]
    if case=="success":
        execute()
        assert records==expected and calls==["uninstall-plan","uninstall","purge-plan","purge"]
    else:
        with pytest.raises(RuntimeError): execute()
        assert len(records)=={"dedicated-created":0,"uninstall-drift":1,"purge-drift":2,"handoff-drift":2}[case]
        if case=="handoff-drift": assert "purge" not in calls

def _offline_table(q,packets=0,handle=1):
    parent={"family":"inet","table":q.TABLE}
    return {"nftables":[{"metainfo":{}},{"table":{"family":"inet","name":q.TABLE,"handle":handle}},
        {"chain":{**parent,"name":"output","type":"filter","hook":"output","policy":"accept"}},
        {"counter":{**parent,"name":q.COUNTER,"packets":packets,"bytes":packets*32}},
        {"rule":{**parent,"chain":"output","expr":[{"match":{}},{"counter":q.COUNTER},{"drop":None}]}}]}


@pytest.mark.parametrize("case",["zero","attempt","changed","extra-rule","bad-counter","wrong-policy"])
def test_offline_counter_evidence_is_bound_to_one_owned_table(case):
    import qualify_offline as q
    initial,_=q.counter_evidence(_offline_table(q))
    document=_offline_table(q,packets=1 if case=="attempt" else 0,handle=2 if case=="changed" else 1)
    if case=="extra-rule": document["nftables"].append(document["nftables"][-1])
    if case=="bad-counter": document["nftables"][3]["counter"]["packets"]=-1
    if case=="wrong-policy": document["nftables"][2]["chain"]["policy"]="drop"
    if case in ("extra-rule","bad-counter","wrong-policy"):
        with pytest.raises(RuntimeError): q.counter_evidence(document)
        return
    binding,count=q.counter_evidence(document)
    assert (binding==initial)==(case!="changed")
    assert count==int(case=="attempt")


@pytest.mark.parametrize("count",[0,1])
def test_offline_exit_requires_zero_egress_even_after_success(monkeypatch,count):
    import qualify_offline as q
    guard=q.OfflineGuard()
    cleaned=[]
    monkeypatch.setattr(guard,"checked_count",lambda:count)
    monkeypatch.setattr(guard,"cleanup",lambda:cleaned.append(True))
    if count:
        with pytest.raises(RuntimeError,match="non-loopback egress"):
            guard.__exit__(None,None,None)
    else:
        assert guard.__exit__(None,None,None) is False
    assert cleaned==[True] and guard.packets==count


@pytest.mark.parametrize("case",["success","egress","wrong-active","database-drift"])
def test_offline_harness_records_only_after_guard_and_postconditions(monkeypatch,tmp_path,case):
    from contextlib import contextmanager
    import qualify_offline as q
    calls=[]
    records=[]
    marker={"db":42}
    class Guard:
        packets=1 if case=="egress" else 0
        def __enter__(self): return self
        def __exit__(self,*a):
            if self.packets: raise RuntimeError("fixture egress")
    monkeypatch.setattr(q,"OfflineGuard",Guard)
    monkeypatch.setattr(q,"fixture_snapshot",lambda:{"unchanged":True})
    monkeypatch.setattr(q,"cluster_binding",lambda *a:dict(marker))
    monkeypatch.setattr(q,"plan_install",lambda *a:({},"a"*64))
    monkeypatch.setattr(q,"install_and_admit",lambda *a:calls.append("install"))
    monkeypatch.setattr(q,"assert_removed_runtime",lambda:None)
    def call(operator,base,op,*opts,**kw):
        calls.append(op)
        if op=="upgrade-stage": return {"candidate":{"version":qa.VERSIONS[1]}}
        if op=="upgrade" and case=="database-drift": marker["db"]=43
        if op=="uninstall-plan": return {"active_version":qa.VERSIONS[0] if case=="wrong-active" else qa.VERSIONS[1],
                "keep_database":True,"uninstall_plan_sha256":"b"*64}
        return {}
    monkeypatch.setattr(q,"operator_call",call)
    def execute():
        q.qualify_offline(None,[],tmp_path,lambda name,**kw:records.append((name,kw)))
    if case=="success":
        execute()
        assert records[0][0]=="offline-install-upgrade-uninstall" and records[0][1]["blocked_packets"]==0
        assert calls==["install","upgrade-stage","upgrade","status","uninstall-plan","uninstall"]
    else:
        with pytest.raises(RuntimeError): execute()
        assert not records
        if case in ("wrong-active","database-drift"): assert "uninstall" not in calls

def test_fault_variant_cannot_be_admitted_as_normal(tmp_path,unsigned):
    row=qa.sign(unsigned,tmp_path/"fault","20261215T000000Z",CONTEXT,variant="migration-failure")
    assert row["variant"]=="migration-failure"
    assert qa.verify(tmp_path/"fault",CONTEXT,expected_variant="migration-failure")==row
    with pytest.raises(ValueError,match="provenance"):
        qa.verify(tmp_path/"fault",CONTEXT)
    normal=qa.sign(unsigned,tmp_path/"normal","20261215T000000Z",CONTEXT)
    assert normal["variant"]=="normal"
    with pytest.raises(ValueError,match="provenance"):
        qa.verify(tmp_path/"normal",CONTEXT,expected_variant="migration-failure")


def test_fault_migration_fixture_is_explicit_new_revision(tmp_path):
    import ast
    import fault_bundle as f
    folder=tmp_path/"alembic/versions"
    folder.mkdir(parents=True)
    path=f.append_failure(tmp_path,"original_head")
    source=path.read_text()
    ns={}
    exec(compile(source,str(path),"exec"),ns)
    assert ns["revision"]==f.REVISION and ns["down_revision"]=="original_head"
    with pytest.raises(RuntimeError,match="INTENTIONAL_MIGRATION_FAILURE"): ns["upgrade"]()
    with pytest.raises(FileExistsError): f.append_failure(tmp_path,"original_head")
    with pytest.raises(ValueError): f.append_failure(tmp_path,"unsafe'head")


@pytest.mark.parametrize("outcome",[True,False])
def test_pre_migration_injection_uses_real_adapter_and_restores_it(outcome):
    from types import SimpleNamespace
    from qualify_failure import fail_after_switch
    calls=[]
    class Host:
        def upgrade_switch(self,execution):
            calls.append(execution)
            return outcome
    original=Host.upgrade_switch
    with fail_after_switch(SimpleNamespace(FreshHost=Host)) as triggered:
        if outcome:
            with pytest.raises(RuntimeError,match="intentional"): Host().upgrade_switch("fixture")
        else:
            assert Host().upgrade_switch("fixture") is False
        assert triggered==([True] if outcome else [])
    assert Host.upgrade_switch is original and calls==["fixture"]


@pytest.mark.parametrize("expected_code,actual_code,expected,actual,accepted",[
    (5,5,"ROLLED_BACK","ROLLED_BACK",True),(6,6,"RECOVERY_REQUIRED","RECOVERY_REQUIRED",True),
    (6,6,"AWAITING_EXPLICIT_RESTORE","RECOVERY_REQUIRED",False),
    (0,6,"RECOVERY_REQUIRED","RECOVERY_REQUIRED",False)])
def test_expected_nonzero_lifecycle_result_is_exact(expected_code,actual_code,expected,actual,accepted):
    from qualify_initial import operator_call
    class Operator:
        def _run(self,argv,*,effect_contract):
            print(json.dumps({"status":actual}))
            return actual_code
    def call():
        return operator_call(Operator(),[],"fixture",effect=True,expected=expected,expected_code=expected_code)
    if accepted: assert call()=={"status":expected}
    else:
        with pytest.raises(RuntimeError): call()

@pytest.mark.parametrize("case",["valid","wrong-expression","missing-file","changed-file"])
def test_control_wheel_metadata_and_exact_license_content(tmp_path,case):
    from email.message import Message
    from types import SimpleNamespace
    from pathlib import PurePosixPath
    from verify_control_wheel import verify,EXPRESSION
    m=Message()
    m["License-Expression"]=EXPRESSION if case!="wrong-expression" else "MIT"
    m["License-File"]="LICENSE"
    rel=PurePosixPath("datarelay_dataplane-0.1.0.dist-info/licenses/LICENSE")
    target=tmp_path/rel
    target.parent.mkdir(parents=True)
    expected=(ROOT/"LICENSE").read_bytes()
    target.write_bytes(expected if case!="changed-file" else b"unrelated")
    dist=SimpleNamespace(metadata=m,files=[] if case=="missing-file" else [rel],locate_file=lambda path:tmp_path/path)
    if case=="valid": verify(dist,expected)
    else:
        with pytest.raises(ValueError): verify(dist,expected)


def test_fault_bundle_derivation_preserves_original_and_verifies_inventory(tmp_path,monkeypatch):
    import fault_bundle as f
    import hashlib
    import sys
    monkeypatch.setattr(f,"identity",lambda:CONTEXT)
    monkeypatch.setattr(sys,"dont_write_bytecode",True)
    builder=f.module("fixture_builder",ROOT/"scripts/native-install/build/build-native-bundle.py")
    verifier=f.module("fixture_verifier",ROOT/"scripts/native-install/lib/verify-bundle.py")
    unsigned=tmp_path/"unsigned"
    for version in qa.VERSIONS:
        payload=tmp_path/("payload-"+version)
        release=payload/"release"
        versions=release/"alembic/versions"
        versions.mkdir(parents=True)
        # Real migrations import application modules from their own release.
        app=release/"app"
        app.mkdir()
        (app/"__init__.py").write_text("")
        (app/"fault_graph_fixture.py").write_text("HEAD='original_head'\n")
        (versions/"original_head.py").write_text(
            "from app.fault_graph_fixture import HEAD\n"
            "revision=HEAD\ndown_revision=None\nbranch_labels=None\ndepends_on=None\n")
        (payload/"VERSION").write_text(version+"\n")
        builder.checksums(release)
        builder.checksums(payload)
        folder=unsigned/version
        folder.mkdir(parents=True)
        archive=folder/f"datarelay-control-native-{version}-noble-amd64.tar.gz"
        builder.write_archive(payload,archive)
        (folder/(archive.name+".sha256")).write_text(f"{qa.digest(archive)}  {archive.name}\n")
    originals={p.relative_to(unsigned):qa.digest(p) for p in unsigned.rglob("*") if p.is_file()}
    output=tmp_path/"fault"
    f.derive(unsigned,output)
    assert {p.relative_to(unsigned):qa.digest(p) for p in unsigned.rglob("*") if p.is_file()}==originals
    assert {p.relative_to(output):qa.digest(p) for p in (output/qa.VERSIONS[0]).iterdir()}=={k:v for k,v in originals.items() if k.parts[0]==qa.VERSIONS[0]}
    target=tmp_path/"verified"
    target.mkdir()
    archive=next((output/qa.VERSIONS[1]).glob("*.tar.gz"))
    verifier.extract_archive(archive,target)
    verifier.verify_inventory(target)
    verifier.verify_inventory(target/"release")
    assert (target/"release/alembic/versions"/f.FILE).is_file()

def test_installed_browser_preflight_is_not_user_acceptance():
    source=(ROOT/"e2e/native-install/browser-preflight.mjs").read_text()
    assert "chromium.launch({headless: true})" in source
    assert "ignoreHTTPSErrors: false" in source
    assert "body.build_identity.git_sha, sha" in source
    assert "user_acceptance_qualified: false" in source
    assert "surface_reconciliation: 'NOT_RUN', full_user_e2e: 'NOT_RUN'" in source
    assert ".fill(" not in source and ".click(" not in source
    workflow=(ROOT/".github/workflows/native-install.yml").read_text()
    assert 'certutil -A -d "sql:$HOME/.pki/nssdb"' in workflow
    assert 'export HOME="$(mktemp -d' in workflow
    assert "ignore-certificate-errors" not in workflow

@pytest.mark.parametrize("case",["protected","group-write","world-write","foreign-owner","symlink"])
def test_hosted_parent_preparation_is_narrow_and_never_changes_owner(tmp_path,monkeypatch,case):
    from types import SimpleNamespace
    import os,stat
    import qualify_initial as q
    parent=tmp_path/"opt"
    target=parent
    target.mkdir()
    mode={"protected":0o755,"group-write":0o775,"world-write":0o777,
          "foreign-owner":0o775,"symlink":0o775}[case]
    target.chmod(mode)
    if case=="symlink":
        parent=tmp_path/"link"
        parent.symlink_to(target)
    def fixed_path(value):
        assert value=="/opt"
        return parent
    real_fstat=os.fstat
    real_fchmod=os.fchmod
    changes=[]
    def fixture_fstat(fd):
        info=real_fstat(fd)
        return SimpleNamespace(st_uid=1234 if case=="foreign-owner" else 0,
            st_gid=info.st_gid,st_mode=info.st_mode,st_dev=info.st_dev,st_ino=info.st_ino)
    def chmod(fd,value):
        changes.append(value)
        real_fchmod(fd,value)
    monkeypatch.setattr(q,"identity",lambda:CONTEXT)
    monkeypatch.setattr(q,"Path",fixed_path)
    # Isolate the simulated host OS to the module under test. Patching
    # the shared os module also changes pytest's capture-file fstat.
    class HostOS:
        def __getattr__(self, name):
            return getattr(os, name)

        geteuid = staticmethod(lambda: 0)
        fstat = staticmethod(fixture_fstat)
        fchmod = staticmethod(chmod)

    monkeypatch.setattr(q, "os", HostOS())
    admitted=[]
    op=SimpleNamespace(tx=SimpleNamespace(protected_dir=lambda p:admitted.append(p)))
    if case in ("foreign-owner","symlink"):
        with pytest.raises(RuntimeError): q.hosted_install_parent(op)
        assert not admitted and not changes and stat.S_IMODE(target.stat().st_mode)==mode
        return
    result=q.hosted_install_parent(op)
    assert result["original_mode"]==format(mode,"04o")
    assert result["admitted_mode"]=="0755" and result["owner_uid"]==0
    assert result["write_bits_removed"]==(mode!=0o755)
    assert changes==([0o755] if mode!=0o755 else [])
    assert admitted==[parent] and stat.S_IMODE(target.stat().st_mode)==0o755


@pytest.mark.parametrize("case", ["all", "skip", "fail", "error", "missing", "exit", "duplicate", "extra"])
def test_mcp_product_evidence_rejects_incomplete_qualification(tmp_path, case):
    from mcp_product_evidence import CASES, summarize
    import xml.etree.ElementTree as ET
    suite = ET.Element("testsuite")
    names = sorted(CASES)
    if case == "missing":
        names.pop()
    if case == "duplicate":
        names.append(names[0])
    if case == "extra":
        names.append("unexpected")
    for i, name in enumerate(names):
        node = ET.SubElement(suite, "testcase", name=name)
        if i == 0 and case in ("skip", "fail", "error"):
            ET.SubElement(node, {"skip": "skipped", "fail": "failure", "error": "error"}[case]).text = "private"
    path = tmp_path / "junit.xml"
    ET.ElementTree(suite).write(path)
    if case in ("duplicate", "extra"):
        with pytest.raises(ValueError):
            summarize(path, 0)
        return
    report = summarize(path, 1 if case == "exit" else 0)
    assert report["status"] == ("PASS" if case == "all" else "FAIL")
    assert report["expected"] == 13
    assert not report["signed_install_qualified"]
    assert not report["public_write_qualified"]
    assert not report["external_ai_client_qualified"]
    assert not report["formal_user_e2e_qualified"]
    assert "private" not in json.dumps(report)


def test_mcp_product_scenario_does_not_run_installer_or_publish_bundle():
    doc = yaml.load((ROOT/".github/workflows/native-install.yml").read_text(), Loader=yaml.BaseLoader)
    steps = {s.get("name"): s for s in doc["jobs"]["alongside-initial"]["steps"]}
    assert steps["Qualify exact MCP product runtime and private SDK journeys"]["if"] == "inputs.scenario == 'mcp-product'"
    for name in ("Build two test-only signed bundles", "Bind artifact proof and key pin to build step outputs",
                 "Run actual initial installation and alongside observations"):
        assert steps[name]["if"] == "inputs.scenario != 'mcp-product'"
    assert "inputs.scenario != 'mcp-product'" in steps["Prepare independent hosted VM fixtures"]["if"]
    assert "inputs.scenario != 'mcp-product'" in doc["jobs"]["pg-nonsuperuser"]["if"]


@pytest.mark.parametrize("fail", [False, True])
def test_mcp_fixture_extension_admin_connection_always_closed(monkeypatch, fail):
    import runpy
    from unittest.mock import MagicMock
    import psycopg2
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    if fail:
        cursor.execute.side_effect = RuntimeError("fixture error")
    connect = MagicMock(return_value=conn)
    monkeypatch.setattr(psycopg2, "connect", connect)
    fixture = runpy.run_path(str(ROOT / "e2e/native-install/pg-nonsuperuser.py"))
    args = dict(host="fixture-socket", port=55792, user="fixture", catalog="gdc_pytest")
    if fail:
        with pytest.raises(RuntimeError, match="fixture error"):
            fixture["provision_extension"](**args)
    else:
        fixture["provision_extension"](**args)
    cursor.execute.assert_called_once_with("CREATE EXTENSION pg_stat_statements")
    conn.close.assert_called_once_with()
    assert [c[0] for c in conn.mock_calls].index("__exit__") < [c[0] for c in conn.mock_calls].index("close")


@pytest.mark.parametrize("count", [0, 1])
def test_mcp_fixture_quiet_catalog_refuses_open_connections(monkeypatch, count):
    import runpy
    from unittest.mock import MagicMock
    import psycopg2
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = (count,)
    connect = MagicMock(return_value=conn)
    monkeypatch.setattr(psycopg2, "connect", connect)
    fixture = runpy.run_path(str(ROOT / "e2e/native-install/pg-nonsuperuser.py"))
    args = dict(host="fixture-socket", port=55792, user="fixture", catalog="gdc_pytest")
    if count:
        with pytest.raises(RuntimeError, match="unexpected open connections"):
            fixture["require_quiet_catalog"](**args)
    else:
        fixture["require_quiet_catalog"](**args)
    connect.assert_called_once_with(host="fixture-socket", port=55792, user="fixture", dbname="postgres")
    cursor.execute.assert_called_once_with("SELECT count(*) FROM pg_stat_activity WHERE datname = %s", ("gdc_pytest",))
    conn.close.assert_called_once_with()


@pytest.mark.parametrize("message,category", [("psycopg2.errors.InsufficientPrivilege: private fixture secret", "DB_PRIVILEGE"), ("OperationalError: private URI", "DB_CONNECTION"), ("UndefinedTable: private name", "DB_SCHEMA"), ("ModuleNotFoundError: private path", "IMPORT_FAILURE"), ("AssertionError: private sample", "ASSERTION"), ("private arbitrary failure", "OTHER")])
def test_mcp_product_diagnostic_categories_never_emit_raw_content(tmp_path, message, category):
    import xml.etree.ElementTree as ET
    from mcp_product_evidence import CASES, summarize
    suite = ET.Element("testsuite")
    name = sorted(CASES)[0]
    entry = ET.SubElement(suite, "testcase", name=name)
    ET.SubElement(entry, "error", message=message).text = "private payload"
    path = tmp_path / "junit.xml"
    ET.ElementTree(suite).write(path)
    result = summarize(path, 1)
    assert result["diagnostic_categories"] == {name: category}
    assert result["status"] == "FAIL" and result["passed"] == 0
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("value", ["a"*64, "a"*64+":"+"B"*64, "https://example.invalid/", "a"*64+":"+"b"*64+"\n"])
def test_mcp_handoff_observation_rejects_non_digest(value):
    from mcp_product_evidence import handoff_receipt
    with pytest.raises(ValueError, match="invalid fixed public fixture observation"):
        handoff_receipt(value)


def test_mcp_handoff_observation_is_optional_and_fixed():
    from mcp_product_evidence import handoff_receipt, HANDOFF_TARGET
    assert handoff_receipt("") is None
    receipt, canonical = handoff_receipt("a"*64+":"+"b"*64)
    assert canonical=="b"*64
    assert receipt["documentation"]["request_url"]==receipt["connectivity"]["target_url"]==HANDOFF_TARGET
    assert receipt["connectivity"]["response_sha256"]=="a"*64
    assert receipt["connectivity"]["records"]==100
    assert receipt["documentation"]["auth_type"]=="no_auth"
    doc=yaml.load((ROOT/".github/workflows/native-install.yml").read_text(),Loader=yaml.BaseLoader)
    assert doc["on"]["workflow_dispatch"]["inputs"]["mcp_handoff_observation"]["default"]==""
    steps=[s for job in doc["jobs"].values() for s in job["steps"] if "DRC_MCP_HANDOFF_OBSERVATION" in s.get("env",{})]
    assert len(steps)==1 and steps[0]["if"]=="inputs.scenario == 'mcp-product'"


@pytest.mark.parametrize("case",["complete","missing","skipped","unexpected"])
def test_mcp_handoff_qualification_requires_exact_live_case(tmp_path, case):
    from mcp_product_evidence import CASES,HANDOFF_CASE,summarize
    import xml.etree.ElementTree as ET
    suite=ET.Element("testsuite")
    for name in sorted(CASES):
        ET.SubElement(suite,"testcase",name=name)
    if case!="missing":
        node=ET.SubElement(suite,"testcase",name=HANDOFF_CASE)
        if case=="skipped":
            ET.SubElement(node,"skipped")
    path=tmp_path/"junit.xml"
    ET.ElementTree(suite).write(path)
    if case=="unexpected":
        with pytest.raises(ValueError):
            summarize(path,0)
        return
    report=summarize(path,0,handoff=True)
    assert report["expected"]==14
    assert report["status"]==("PASS" if case=="complete" else "FAIL")
    assert report["public_handoff_fixture_qualified"]==(case=="complete")
    assert not report["external_ai_client_qualified"] and not report["signed_install_qualified"]


@pytest.mark.parametrize("case", ["success", "nonzero", "invalid-json", "wrong-status", "non-object"])
def test_public_cli_observation_checks_exit_and_status_without_raw_output(monkeypatch, capsys, case):
    from types import SimpleNamespace
    import qualify_initial as q
    def run(argv, **kwargs):
        assert argv == ["bash", str(q.LIB.parent / "operator.sh"), "status", "--bundle", "fixture"]
        assert kwargs == {"cwd": q.ROOT, "capture_output": True, "text": True, "timeout": 180}
        output = {"success": '{"status":"ALREADY_INSTALLED"}', "invalid-json": "private diagnostic",
                  "wrong-status": '{"status":"WRONG"}', "non-object": "[]"}.get(case, "private diagnostic")
        return SimpleNamespace(returncode=6 if case=="nonzero" else 0, stdout=output, stderr="private diagnostic")
    monkeypatch.setattr(q.subprocess,"run",run)
    operator=SimpleNamespace(READ_OPERATIONS=("status",))
    if case=="success":
        assert q.operator_call(operator,["--bundle","fixture"],"status",expected="ALREADY_INSTALLED")=={"status":"ALREADY_INSTALLED"}
    else:
        with pytest.raises(RuntimeError) as exc:
            q.operator_call(operator,["--bundle","fixture"],"status",expected="ALREADY_INSTALLED")
        assert "private diagnostic" not in str(exc.value)
    assert capsys.readouterr()==("", "")


def test_public_wrapper_does_not_admit_internal_effect(monkeypatch):
    from types import SimpleNamespace
    import qualify_initial as q
    def unexpected(*args,**kwargs):
        pytest.fail("effect reached public subprocess")
    monkeypatch.setattr(q.subprocess,"run",unexpected)
    with pytest.raises(RuntimeError,match="unknown public operation"):
        q.operator_call(SimpleNamespace(READ_OPERATIONS=("status",)),[],"install")
