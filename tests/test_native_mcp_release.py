"""Cross-release admission and durable candidate stage; no live host effects."""
from copy import deepcopy
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/native-install/lib"))
import install_mcp_release as release
import install_mcp_resources as resources
import install_mcp_transition as profile
import install_transaction as tx
import install_upgrade as upgrade

@pytest.fixture
def inputs():
    original = dict(version="1.0.0", artifact_sha256="a"*64, mode="dedicated", plan_sha256="b"*64)
    history = profile.history_binding(original, [], current="releases/1.0.0",
        release_tree_sha256="c"*64, revision="same_head")
    source = {key: "a"*64 for key in resources.DIGESTS}
    source.update(artifact_sha256="a"*64, release_tree_sha256="c"*64,
        runtime_profile="mcp", installation_authorized=False, issuer="https://control.example",
        catalog="control", role="service", database_oid=1234, server_version=160016,
        revision="same_head", schema_version=1)
    snapshot = dict(history=history, admission=source, resources_sha256="d"*64,
        configuration_receipt_sha256="e"*64, profile_history_sha256="f"*64,
        scheduler=dict(MainPID="123", InvocationID="a"*32, ExecMainStartTimestampMonotonic="456"))
    target = dict(version="1.1.0", artifact_sha256="1"*64, runtime_profile="mcp",
                  runtime_profile_lock_sha256="2"*64, manifest_sha256="3"*64)
    plan = release.request(snapshot, target, candidate_payload_sha256="4"*64)
    evidence = dict(source)
    evidence.update(artifact_sha256="1"*64, runtime_profile_lock_sha256="2"*64,
        release_tree_sha256="5"*64, payload_inventory_sha256="4"*64, plan_sha256="6"*64)
    preparation = {**target, "status":"PREPARED", "phase":"complete", "installation_authorized":False,
        "release_tree_sha256":"5"*64, "payload_inventory_sha256":"4"*64,
        "release_path":"/fixture/releases/1.1.0", "installed_distributions":68,
        "canonical":dict(version="1.1.0", artifact_sha256="1"*64, manifest_sha256="3"*64,
                         signature_verified=True, artifact_integrity_verified=True,
                         publisher_trust_pin_verified=True, installation_authorized=False)}
    candidate_inputs = dict(identity={"device":1,"inode":2}, tree_sha256="5"*64, revision="same_head",
        head="same_head", configuration=dict(before_sha256="7"*64, after_sha256="7"*64, added_keys=[]),
        units=[], package_actions=[], payload_sha256="4"*64)
    return original, target, plan, evidence, preparation, candidate_inputs

def compat(inputs, source_schema="8"*64, candidate_schema="8"*64):
    _, _, plan, evidence, preparation, candidate_inputs = inputs
    return release.compatibility(plan, evidence, preparation, candidate_inputs,
        source_schema=source_schema, candidate_schema=candidate_schema)

def test_stage_exact_upgrade_receipt_preserves_origin_and_refuses_execution(tmp_path, inputs):
    original, target, plan, evidence, preparation, candidate_inputs = inputs
    proof = compat(inputs)
    calls=[]
    def observe(row):
        calls.append(row is not None)
        if row is not None:
            assert tx.read_json(tmp_path / upgrade.RECEIPT) == row
        return plan["source"]
    with tx.exclusive(tmp_path):
        result = release.stage(tmp_path, original, target, plan, confirm="PREPARE_MCP_RELEASE",
            expected_plan_sha256=upgrade.digest(plan), observe_source=observe,
            prepare_candidate=lambda:(candidate_inputs,proof))
        assert upgrade.read(tmp_path, original) == result
        assert upgrade.read_chain(tmp_path, original) == [result]
        assert result["status"] == "PREPARED"
        assert release.validate_staged(result) == proof
        with pytest.raises(tx.RecoveryRequired, match="MCP cross-release"):
            upgrade.Execution.start(tmp_path, original, result)
        assert tx.read_json(tmp_path / upgrade.RECEIPT) == result
    assert calls == [False,True]
    assert proof["database_restore_allowed"] is False
    assert proof["activation_authorized"] is False

@pytest.mark.parametrize("key", release.STABLE)
def test_candidate_rejects_catalog_revision_or_configuration_drift(inputs, key):
    evidence=inputs[3]
    evidence[key] = evidence[key]+1 if type(evidence[key]) is int else "9"*64 if key.endswith("sha256") else "changed"
    with pytest.raises((ValueError, tx.RecoveryRequired)):
        compat(inputs)

@pytest.mark.parametrize("case", ["schema", "revision", "config", "units", "packages", "lock", "inventory", "tree"])
def test_reject_incompatible_candidate(inputs, case):
    _,_,_,evidence,_,candidate_inputs=inputs
    if case == "schema":
        with pytest.raises(tx.RecoveryRequired):
            compat(inputs,candidate_schema="9"*64)
        return
    if case == "revision":
        candidate_inputs["head"]="different"
    elif case == "config":
        candidate_inputs["configuration"]["added_keys"]=["NEW_KEY"]
    elif case == "units":
        candidate_inputs["units"]=[{"kind":"unit"}]
    elif case == "packages":
        candidate_inputs["package_actions"]=[{"package":"new"}]
    elif case == "lock":
        evidence["runtime_profile_lock_sha256"]="9"*64
    elif case == "inventory":
        candidate_inputs["payload_sha256"]="9"*64
    else:
        candidate_inputs["tree_sha256"]="9"*64
    with pytest.raises(tx.RecoveryRequired):
        compat(inputs)

@pytest.mark.parametrize("point", ["confirmation", "source", "prepare", "after"])
def test_stage_refusal_never_activates_or_replays(tmp_path, inputs, point):
    original, target, plan, evidence, preparation, candidate_inputs = inputs
    proof=compat(inputs)
    effects=[]
    def observe(row):
        return {} if point=="source" or point=="after" and row is not None else plan["source"]
    def prepare():
        effects.append("prepare")
        if point=="prepare":
            raise OSError("injected")
        return candidate_inputs,proof
    with tx.exclusive(tmp_path):
        with pytest.raises((ValueError,OSError,tx.RecoveryRequired)):
            release.stage(tmp_path,original,target,plan,
                confirm="bad" if point=="confirmation" else "PREPARE_MCP_RELEASE",
                expected_plan_sha256=upgrade.digest(plan),observe_source=observe,prepare_candidate=prepare)
        if point in ("confirmation","source"):
            assert not (tmp_path/upgrade.RECEIPT).exists()
            assert not effects
        else:
            assert effects==["prepare"]
            row=upgrade.read(tmp_path,original)
            assert row["status"]=="RECOVERY_REQUIRED" and row["phase"]=="STAGING"
            assert row["mcp_request"] == plan
            with pytest.raises(tx.RecoveryRequired):
                release.stage(tmp_path,original,target,plan,confirm="PREPARE_MCP_RELEASE",
                    expected_plan_sha256=upgrade.digest(plan),observe_source=observe,prepare_candidate=prepare)
            assert effects==["prepare"]

def test_receipt_semantics_reject_rehashed_activation_or_restore(inputs,tmp_path):
    original,target,plan,evidence,preparation,candidate_inputs=inputs
    with tx.exclusive(tmp_path):
        result=release.stage(tmp_path,original,target,plan,confirm="PREPARE_MCP_RELEASE",
            expected_plan_sha256=upgrade.digest(plan),observe_source=lambda row:plan["source"],
            prepare_candidate=lambda:(candidate_inputs,compat(inputs)))
    for key in ("activation_authorized","database_restore_allowed"):
        forged=deepcopy(result)
        forged["mcp_compatibility"][key]=True
        forged["preparation_sha256"]=upgrade.digest({k:v for k,v in forged.items()
            if k not in ("status","phase","execution","preparation_sha256")})
        with pytest.raises(tx.RecoveryRequired):
            upgrade.validate_binding(forged,original)


def test_private_host_stage_and_readback_refuses_seal_drift(tmp_path, inputs, monkeypatch):
    import install_host as host
    original,target,plan,evidence,preparation,candidate_inputs=inputs
    root=tmp_path/"root"
    root.mkdir()
    releases=root/"releases"
    releases.mkdir()
    source=releases/"1.0.0"
    source.mkdir()
    schema=source/release.SCHEMA
    schema.parent.mkdir(parents=True)
    schema.write_text("private v1 schema")
    backend=object.__new__(host.McpCapableFreshHost)
    backend.release=source
    backend.config=tmp_path/"product.env"
    backend.plan={"runtime_profile":"mcp","runtime_profile_lock_sha256":"a"*64}
    candidate_payload=tmp_path/"candidate-payload"
    candidate_payload.mkdir()
    workspace=tmp_path/"workspace"
    workspace.mkdir()
    monkeypatch.setattr(host,"ROOT",root)
    monkeypatch.setattr(host,"_committed_install_record_locked",lambda *a,**kw:original)
    monkeypatch.setattr(backend,"_reauthenticate_mcp_candidate",lambda *a:None)
    monkeypatch.setattr(backend,"_mcp_release_request_locked",lambda *a,**kw:(original,plan))
    monkeypatch.setattr(backend,"verify_directory",lambda path:host.identity(path))
    monkeypatch.setattr(host,"verified_payload_digest",lambda path:plan["candidate_payload_sha256"])
    monkeypatch.setattr(backend,"_upgrade_candidate_inputs",lambda *a,**kw:dict(candidate_inputs))
    monkeypatch.setattr(backend,"_verify_mcp_overlay_compatibility",lambda candidate:None)
    monkeypatch.setattr(host,"admit_prepared_mcp",lambda *a,**kw:dict(evidence))
    def prepare(candidate,*args,**kw):
        candidate.mkdir()
        path=candidate/release.SCHEMA
        path.parent.mkdir(parents=True)
        path.write_bytes(schema.read_bytes())
        host.prepare.seal_release(candidate)
        seal=host.prepare.sealed_tree_digest(candidate)
        candidate_inputs.update(tree_sha256=seal,identity=host.identity(candidate))
        evidence["release_tree_sha256"]=seal
        preparation.update(release_path=str(candidate),release_tree_sha256=seal)
        return {k:v for k,v in preparation.items() if k in (
            "release_path","release_tree_sha256","payload_inventory_sha256","runtime_profile",
            "runtime_profile_lock_sha256","canonical","installed_distributions")}
    monkeypatch.setattr(host.prepare,"prepare_candidate",prepare)
    result=backend.prepare_mcp_upgrade(candidate_payload,target,{},workspace,
        operator_config=tmp_path/"operator",expected_revision="same_head",
        confirm="PREPARE_MCP_RELEASE",expected_plan_sha256=upgrade.digest(plan))
    assert result["mcp_request"]==plan
    def verify():
        return backend.verify_mcp_upgrade_prepared(candidate_payload,target,{},workspace,
            operator_config=tmp_path/"operator",expected_revision="same_head",
            expected_receipt_sha256=upgrade.digest(result))
    assert verify()==result
    path=releases/"1.1.0"/release.SCHEMA
    path.write_text("changed")
    with pytest.raises(tx.RecoveryRequired,match="seal"):
        verify()
    assert tx.read_json(root/upgrade.RECEIPT)==result
    assert not (root/"current").exists()
    for method in (backend.execute_prepared_upgrade,backend.execute_rollback,
                   backend.restore_installed,backend.stage_retained_reinstall):
        with pytest.raises(tx.RecoveryRequired):
            method()


@pytest.fixture
def switch_fixture(tmp_path, inputs):
    import install_mcp_switch as switch
    original,target,plan,evidence,preparation,candidate_inputs=inputs
    for version in ("1.0.0","1.1.0"):
        (tmp_path/"releases"/version).mkdir(parents=True)
    (tmp_path/"current").symlink_to("releases/1.0.0")
    with tx.exclusive(tmp_path):
        prepared=release.stage(tmp_path,original,target,plan,confirm="PREPARE_MCP_RELEASE",
            expected_plan_sha256=upgrade.digest(plan),observe_source=lambda row:plan["source"],
            prepare_candidate=lambda:(candidate_inputs,compat(inputs)))
    state={"running":True,"grant":"9"*64,"fail":None}
    calls=[]
    def observe():
        return dict(version=tx.current_target(tmp_path).split("/")[-1],running=state["running"],
            health=state["running"],source_admission=plan["source"]["admission"],
            candidate_admission=evidence, configuration_receipt_sha256=plan["source"]["configuration_receipt_sha256"],
            profile_history_sha256=plan["source"]["profile_history_sha256"],
            owned_resources_sha256="0"*64,grant_state_sha256=state["grant"])
    def quiesce():
        calls.append("stop")
        state["running"]=False
        if state["fail"]=="stop":
            raise OSError("fixture stop after effect")
        return True
    def activate():
        calls.append("start")
        if state["fail"]=="start-before":
            raise OSError("fixture start before effect")
        state["running"]=True
        if state["fail"]=="start-after":
            raise OSError("fixture start after effect")
        return True
    def execute():
        with tx.exclusive(tmp_path):
            return switch.execute(tmp_path,original,prepared,confirm="SWITCH_MCP_RELEASE",
                expected_receipt_sha256=upgrade.digest(prepared),admit=lambda:prepared,
                observe=observe,quiesce=quiesce,activate=activate)
    def recover(reverse=False):
        with tx.exclusive(tmp_path):
            row=upgrade.read(tmp_path,original)
            action=switch.reverse if reverse else switch.complete
            return action(tmp_path,original,confirm="REVERSE_INTERRUPTED_MCP_RELEASE" if reverse else "COMPLETE_MCP_RELEASE",
                expected_receipt_sha256=upgrade.digest(row),admit=lambda row:True,
                observe=observe,quiesce=quiesce,activate=activate)
    return original, prepared, state, calls, execute, recover


def test_mcp_switch_commit_and_canonical_history(switch_fixture,tmp_path):
    original,prepared,state,calls,execute,recover=switch_fixture
    result=execute()
    assert result["status"]=="COMMITTED"
    assert tx.current_target(tmp_path)=="releases/1.1.0"
    assert calls==["stop","start"]
    assert upgrade.read_chain(tmp_path,original)==[result]
    assert upgrade.terminal_source(original,result)["version"]=="1.1.0"
    assert result["execution"]["baseline"]["grant_state_sha256"]==result["execution"]["terminal"]["grant_state_sha256"]
    from install_mcp_switch import terminal_binding
    binding=terminal_binding(result)
    assert binding["active"]==result["candidate"]
    assert binding["effective_admission"]==result["mcp_compatibility"]["candidate_admission"]
    assert binding["ownership_admission"]==result["mcp_request"]["source"]["admission"]
    assert binding["activation_authorized"] is False
    with pytest.raises(tx.RecoveryRequired):
        recover(reverse=True)


@pytest.mark.parametrize("point",["stop","start-before","start-after"])
@pytest.mark.parametrize("reverse",[False,True])
def test_mcp_switch_interrupted_effect_and_explicit_recovery(switch_fixture,tmp_path,point,reverse):
    original,prepared,state,calls,execute,recover=switch_fixture
    state["fail"]=point
    with pytest.raises(OSError):
        execute()
    assert upgrade.read(tmp_path,original)["status"]=="RECOVERY_REQUIRED"
    state["fail"]=None
    result=recover(reverse=reverse)
    assert result["status"]==("ROLLED_BACK" if reverse else "COMMITTED")
    assert tx.current_target(tmp_path)==("releases/1.0.0" if reverse else "releases/1.1.0")
    assert state["running"]
    assert upgrade.terminal_source(original,result)["version"]==("1.0.0" if reverse else "1.1.0")
    if not reverse and point=="start-after":
        assert calls==["stop","start"]
    if not reverse and point=="stop":
        assert calls==["stop","start"]


def test_mcp_switch_grant_drift_refuses_recovery(switch_fixture,tmp_path):
    original,prepared,state,calls,execute,recover=switch_fixture
    state["fail"]="start-before"
    with pytest.raises(OSError):
        execute()
    row=upgrade.read(tmp_path,original)
    state["fail"]=None
    state["grant"]="8"*64
    before=list(calls)
    for reverse in (False,True):
        with pytest.raises(tx.RecoveryRequired):
            recover(reverse=reverse)
    assert calls==before
    assert upgrade.read(tmp_path,original)==row
