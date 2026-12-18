"""Concrete profile adapter with owned files, private simulated service manager."""
import hashlib
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/native-install/lib"))
import install_mcp_host as host
import install_mcp_resources as resources
import install_mcp_transition as transition
import install_nginx as nginx
import install_service as services
import install_transaction as tx
import install_upgrade as upgrade


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    root, directory, systemd, tmpfiles = (tmp_path / name for name in ("install", "etc", "systemd", "tmpfiles"))
    for path in (root, directory, systemd, tmpfiles):
        path.mkdir(mode=0o700)
    release = root / "releases/1.0.0"
    shutil.copytree(ROOT / "packaging/native", release / "packaging/native")
    (root / "current").symlink_to("releases/1.0.0")
    monkeypatch.setattr(services, "ROOT", root)
    monkeypatch.setattr(services, "SYSTEMD", systemd)
    monkeypatch.setattr(services, "TMPFILES_DIR", tmpfiles)
    source = tmp_path / "operator.json"
    source.write_text('{"enabled":true}')
    source.chmod(0o600)
    evidence = {key: "a"*64 for key in resources.DIGESTS}
    evidence.update(runtime_profile="mcp", installation_authorized=False,
        configuration_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        issuer="https://control.example", catalog="fixture", role="fixture",
        revision="fixture_head", database_oid=42, server_version=160016, schema_version=1)
    original = dict(version="1.0.0", artifact_sha256=evidence["artifact_sha256"],
                    mode="external", plan_sha256="b"*64, revision=evidence["revision"])
    history = transition.history_binding(original, [], current="releases/1.0.0",
        release_tree_sha256=evidence["release_tree_sha256"], revision=evidence["revision"])
    options = dict(directory_identity=resources.identity(directory.stat()), service_gid=directory.stat().st_gid)
    services.stage_files(release, root, dedicated=False, systemd=systemd, tmpfiles=tmpfiles)
    options.update(dedicated=False, systemd=systemd, tmpfiles=tmpfiles)
    context = dict(history=history, admission=evidence, options=options)
    state = dict(loaded=False, active=True, fail=None, scheduler="a"*32, health=True)
    commands = []
    target = systemd / (services.API + ".d") / services.MCP_DROPIN

    def manager(*args, **kw):
        action, unit = args[1], args[-1]
        if action != "show":
            commands.append(action)
            if state["fail"] == action:
                raise OSError("fixture failure before systemd effect")
            if action == "stop":
                assert unit == services.API
                state["active"] = False
            elif action == "start":
                assert unit == services.API
                state["active"] = True
            elif action == "daemon-reload":
                state["loaded"] = target.exists()
            else:
                raise AssertionError(action)
            return SimpleNamespace(returncode=0, stdout="")
        fields = next(a for a in args if a.startswith("--property=")).split("=",1)[1].split(",")
        active = (unit in (services.TARGET, services.SCHEDULER, "network-online.target")
                  or unit == services.API and state["active"])
        values = dict(MainPID="123", InvocationID=state["scheduler"], ExecMainStartTimestampMonotonic="456",
            LoadState="loaded", ActiveState="active" if active else "inactive",
            SubState="running" if active else "dead", FragmentPath=str(systemd / unit),
            DropInPaths=" ".join(services.expected_dropins(unit, dedicated=False, with_mcp=state["loaded"])),
            NeedDaemonReload="yes" if unit == services.API and target.exists() != state["loaded"] else "no",
            Job="", UnitFileState="enabled" if unit == services.TARGET else "static",
            Wants="network-online.target", PrivateTmp="yes")
        return SimpleNamespace(returncode=0, stdout="\n".join(f"{k}={values.get(k,'')}" for k in fields))

    adapter = host.ProfileHost(release, directory, root, dedicated=False, context=lambda: context,
        health=lambda profile: state["health"] and (profile == "mcp") == state["loaded"], run=manager)
    assert adapter.stage_configuration(source, confirm="MCP_PROFILE_STAGE_CONFIGURATION",
        expected_admission_sha256=resources.binding(evidence))["status"] == "PUBLISHED"
    assert not commands
    return adapter, state, commands, target, context


def begin(adapter, source="base", target="mcp", previous=None):
    plan = adapter.plan(source=source, target=target)
    return plan, adapter.execute(plan, confirm="MCP_PROFILE_TRANSITION",
        expected_plan_sha256=upgrade.digest(plan), expected_previous_sha256=previous)


def test_actual_owned_file_composition_and_reverse(fixture):
    adapter, state, commands, target, context = fixture
    base = (adapter.root / ".install-units.json").read_bytes()
    cfg = (adapter.directory / resources.CONFIG).read_bytes()
    plan, first = begin(adapter)
    assert first["status"] == "COMMITTED" and target.is_file()
    _, second = begin(adapter, "mcp", "base", upgrade.digest(first))
    assert second["status"] == "COMMITTED" and not target.exists()
    _, third = begin(adapter, "base", "mcp", upgrade.digest(second))
    assert third["status"] == "COMMITTED" and target.is_file()
    assert commands == ["stop", "daemon-reload", "start"]*3
    assert (adapter.root / ".install-units.json").read_bytes() == base
    assert (adapter.directory / resources.CONFIG).read_bytes() == cfg


@pytest.mark.parametrize("failure", ["stop", "daemon-reload", "start"])
def test_explicit_recovery_completes_only_observed_prefix(fixture, failure):
    adapter, state, commands, target, context = fixture
    plan = adapter.plan(source="base", target="mcp")
    state["fail"] = failure
    with pytest.raises(OSError):
        adapter.execute(plan, confirm="MCP_PROFILE_TRANSITION", expected_plan_sha256=upgrade.digest(plan))
    before = tx.read_json(adapter.root / transition.RECEIPT)
    assert before["status"] == "RECOVERY_REQUIRED"
    state["fail"] = None
    with pytest.raises(tx.RecoveryRequired):
        adapter.complete(plan, confirm="MCP_PROFILE_COMPLETE", expected_receipt_sha256="0"*64)
    result = adapter.complete(plan, confirm="MCP_PROFILE_COMPLETE", expected_receipt_sha256=upgrade.digest(before))
    assert result["status"] == "COMMITTED" and target.is_file()
    assert commands.count(failure) == 2
    assert all(commands.count(name) == 1 for name in ("stop", "daemon-reload", "start") if name != failure)


def test_uncertain_file_effect_reconciles_then_completes(fixture, monkeypatch):
    adapter, state, commands, target, context = fixture
    plan = adapter.plan(source="base", target="mcp")
    original = tx.atomic_json
    def interrupt(path, row, **kw):
        if path.name == resources.DROPIN_RECEIPT and row["status"] == "ENABLED":
            raise OSError("fixture after publication")
        return original(path, row, **kw)
    with monkeypatch.context() as m:
        m.setattr(tx, "atomic_json", interrupt)
        with pytest.raises(OSError):
            adapter.execute(plan, confirm="MCP_PROFILE_TRANSITION", expected_plan_sha256=upgrade.digest(plan))
    row = tx.read_json(adapter.root / transition.RECEIPT)
    assert row["phase"] == "CHANGE_RESOURCES" and target.exists()
    inode = target.stat().st_ino
    with pytest.raises(tx.RecoveryRequired):
        adapter.complete(plan, confirm="MCP_PROFILE_COMPLETE", expected_receipt_sha256=upgrade.digest(row))
    adapter.reconcile_files(plan, confirm="MCP_PROFILE_RECONCILE_FILES", expected_receipt_sha256=upgrade.digest(row))
    result = adapter.complete(plan, confirm="MCP_PROFILE_COMPLETE", expected_receipt_sha256=upgrade.digest(row))
    assert result["status"] == "COMMITTED" and target.stat().st_ino == inode
    assert commands == ["stop", "daemon-reload", "start"]


@pytest.mark.parametrize("drift", ["scheduler", "admission", "health"])
def test_recovery_rejects_changed_runtime_or_admission(fixture, drift):
    adapter, state, commands, target, context = fixture
    plan = adapter.plan(source="base", target="mcp")
    state["fail"] = "start"
    with pytest.raises(OSError):
        adapter.execute(plan, confirm="MCP_PROFILE_TRANSITION", expected_plan_sha256=upgrade.digest(plan))
    row = tx.read_json(adapter.root / transition.RECEIPT)
    state["fail"] = None
    if drift == "scheduler":
        state["scheduler"] = "b"*32
    elif drift == "admission":
        context["admission"]["database_oid"] += 1
    else:
        state["health"] = False
        state["active"] = True
    count = len(commands)
    with pytest.raises(tx.RecoveryRequired):
        adapter.complete(plan, confirm="MCP_PROFILE_COMPLETE", expected_receipt_sha256=upgrade.digest(row))
    assert len(commands) == count


@pytest.mark.parametrize("enabled,mode,expected", [
    (True,"valid",True), (True,"wrong-issuer",False), (True,"registration",False),
    (True,"wrong-resource",False), (True,"html",False), (False,"html",True),
    (False,"404",True), (False,"valid",False), (False,"redirect",False)])
def test_profile_https_exact_read_only_metadata(monkeypatch, enabled, mode, expected):
    issuer = "https://control.example:18443"
    calls = []
    monkeypatch.setattr(nginx, "verify_https", lambda **kw: True)
    class Connection:
        def request(self, method, path, headers):
            assert method == "GET" and headers == {"Host": "control.example:18443"}
            self.path = path
            calls.append(path)
        def getresponse(self):
            status, ct = 200, "application/json"
            doc = ({"issuer": issuer, "authorization_endpoint": issuer+"/authorize", "token_endpoint":issuer+"/token"}
                   if self.path.endswith("authorization-server") else
                   {"resource":issuer+"/mcp", "authorization_servers":[issuer]})
            if mode == "wrong-issuer":
                doc["issuer"] = "https://other.invalid"
            elif mode == "registration":
                doc["registration_endpoint"] = issuer+"/register"
            elif mode == "wrong-resource":
                doc["resource"] = issuer+"/wrong"
            elif mode == "html":
                ct = "text/html"
            elif mode == "404":
                status = 404
            elif mode == "redirect":
                status = 302
            body = json.dumps(doc).encode() if ct == "application/json" else b"<html>UI</html>"
            return SimpleNamespace(status=status, getheader=lambda *a:ct, read=lambda n:body)
        def close(self):
            pass
    monkeypatch.setattr(nginx, "local_https_connection", lambda **kw: ("control.example", Connection))
    assert nginx.verify_profile_https(port=18443, server_name="control.example", cert=Path("fixture"),
                                      issuer=issuer, enabled=enabled) is expected
    assert calls


def test_release_source_snapshot_requires_disabled_settled_profile(fixture):
    import install_mcp_release as lifecycle
    adapter, state, commands, target, context = fixture
    with tx.exclusive(adapter.root):
        initial = lifecycle.source_snapshot(adapter)
    assert initial["admission"] == context["admission"]
    assert not commands
    _, first = begin(adapter)
    with tx.exclusive(adapter.root):
        with pytest.raises(tx.RecoveryRequired, match="disable MCP"):
            lifecycle.source_snapshot(adapter)
    _, second = begin(adapter,"mcp","base",upgrade.digest(first))
    with tx.exclusive(adapter.root):
        ready = lifecycle.source_snapshot(adapter)
    assert ready["profile_history_sha256"] == upgrade.digest([first,second])
    assert ready["configuration_receipt_sha256"] == initial["configuration_receipt_sha256"]
    assert ready["resources_sha256"] == initial["resources_sha256"]


def test_pending_release_profile_adapter_is_observation_only(fixture):
    adapter,state,commands,target,context=fixture
    adapter.observation_only=True
    assert adapter.observe()["loaded_profile"]=="base"
    plan=adapter.plan(source="base",target="mcp")
    for call in (
        lambda:adapter.execute(plan,confirm="MCP_PROFILE_TRANSITION",expected_plan_sha256=upgrade.digest(plan)),
        lambda:adapter.complete(plan,confirm="MCP_PROFILE_COMPLETE",expected_receipt_sha256="a"*64),
        lambda:adapter.reconcile_files(plan,confirm="MCP_PROFILE_RECONCILE_FILES",expected_receipt_sha256="a"*64),
        lambda:adapter.stage_configuration(Path("unused"),confirm="MCP_PROFILE_STAGE_CONFIGURATION",
            expected_admission_sha256="a"*64)):
        with pytest.raises(tx.RecoveryRequired,match="observation only"):
            call()
    assert not commands and not target.exists()


@pytest.mark.parametrize("prior_transitions", [False, True])
@pytest.mark.parametrize("reverse_switch", [False, True])
def test_cross_release_profile_bridge_preserves_owned_resources(fixture, prior_transitions, reverse_switch):
    import install_mcp_release as lifecycle
    import install_mcp_switch as switch
    adapter, state, commands, target, context = fixture
    root = adapter.root
    previous = None
    if prior_transitions:
        _, first = begin(adapter)
        _, previous = begin(adapter, "mcp", "base", upgrade.digest(first))
    original = dict(version="1.0.0", artifact_sha256=context["admission"]["artifact_sha256"],
        mode="external", plan_sha256="b"*64, revision=context["admission"]["revision"])
    tx.atomic_json(root / ".install-transaction.json", original)
    old_config = (root / resources.RECEIPT).read_bytes()
    old_identity = (adapter.directory / resources.CONFIG).stat().st_ino
    old_units = (root / ".install-units.json").read_bytes()
    old_rows = transition.read_chain(root)
    candidate = root / "releases/1.1.0"
    shutil.copytree(adapter.release / "packaging", candidate / "packaging")
    doc = dict(version="1.1.0", artifact_sha256="1"*64, runtime_profile="mcp",
        runtime_profile_lock_sha256="2"*64, manifest_sha256="3"*64)
    evidence = {**context["admission"], "artifact_sha256":"1"*64,
        "runtime_profile_lock_sha256":"2"*64, "release_tree_sha256":"5"*64,
        "payload_inventory_sha256":"4"*64, "plan_sha256":"6"*64}
    with tx.exclusive(root):
        snapshot = lifecycle.source_snapshot(adapter)
        plan = lifecycle.request(snapshot, doc, candidate_payload_sha256="4"*64)
        preparation = {**doc, "status":"PREPARED", "phase":"complete", "installation_authorized":False,
            "release_tree_sha256":"5"*64, "payload_inventory_sha256":"4"*64,
            "release_path":str(candidate), "installed_distributions":68,
            "canonical":dict(version="1.1.0", artifact_sha256="1"*64, manifest_sha256="3"*64,
                signature_verified=True, artifact_integrity_verified=True,
                publisher_trust_pin_verified=True, installation_authorized=False)}
        inputs = dict(identity={"device":1,"inode":2}, tree_sha256="5"*64,
            revision=evidence["revision"], head=evidence["revision"],
            configuration=dict(before_sha256="7"*64, after_sha256="7"*64, added_keys=[]),
            units=[], package_actions=[], payload_sha256="4"*64)
        proof = lifecycle.compatibility(plan,evidence,preparation,inputs,
            source_schema="8"*64,candidate_schema="8"*64)
        prepared = lifecycle.stage(root,original,doc,plan,
            confirm="PREPARE_MCP_RELEASE",expected_plan_sha256=upgrade.digest(plan),
            observe_source=lambda row:snapshot,prepare_candidate=lambda:(inputs,proof))
        running = [True]
        def observe():
            return dict(version=tx.current_target(root).split("/")[-1],running=running[0],
                health=running[0],source_admission=snapshot["admission"],candidate_admission=evidence,
                configuration_receipt_sha256=snapshot["configuration_receipt_sha256"],
                profile_history_sha256=snapshot["profile_history_sha256"],
                owned_resources_sha256="9"*64,grant_state_sha256="0"*64)
        def stop():
            running[0]=False
            return True
        def start():
            if reverse_switch and tx.current_target(root)=="releases/1.1.0":
                raise OSError("fixture failed target start")
            running[0]=True
            return True
        args=dict(admit=lambda:prepared,observe=observe,quiesce=stop,activate=start)
        if reverse_switch:
            with pytest.raises(OSError):
                switch.execute(root,original,prepared,confirm="SWITCH_MCP_RELEASE",
                    expected_receipt_sha256=upgrade.digest(prepared),**args)
            interrupted=upgrade.read(root,original)
            event=switch.reverse(root,original,confirm="REVERSE_INTERRUPTED_MCP_RELEASE",
                expected_receipt_sha256=upgrade.digest(interrupted),admit=lambda row:True,
                observe=observe,quiesce=stop,activate=start)
        else:
            event=switch.execute(root,original,prepared,confirm="SWITCH_MCP_RELEASE",
                expected_receipt_sha256=upgrade.digest(prepared),**args)
    bridge=switch.terminal_binding(event)
    effective=bridge["effective_admission"]
    history=transition.history_binding(original,[event],current=tx.current_target(root),
        release_tree_sha256=effective["release_tree_sha256"],revision=effective["revision"])
    new_context={**context,"history":history,"admission":effective,
        "ownership_admission":bridge["ownership_admission"],
        "release_bridge_sha256":bridge["upgrade_receipt_sha256"]}
    new_adapter=host.ProfileHost(root/"releases"/bridge["active"]["version"],
        adapter.directory,root,dedicated=False,context=lambda:new_context,
        health=adapter.health,run=adapter.adapters["base"].run)
    before=upgrade.digest(previous) if previous else None
    next_plan=new_adapter.plan(source="base",target="mcp")
    assert next_plan["source_resources_sha256"]==snapshot["resources_sha256"]
    with tx.exclusive(root):
        new_snapshot=lifecycle.source_snapshot(new_adapter)
    assert new_snapshot["admission"]==effective
    assert new_snapshot["ownership_admission"]==snapshot["admission"]
    assert new_snapshot["configuration_receipt_sha256"]==snapshot["configuration_receipt_sha256"]
    # Exact persisted terminal event is required even when prior history is empty.
    for forged in ({**next_plan,"release_bridge_sha256":"f"*64},
                   {**next_plan,"history":{**history,"history_sha256":"f"*64}}):
        with pytest.raises(tx.RecoveryRequired):
            transition.verify_lineage(root,old_rows,forged)
    _, enabled=begin(new_adapter,previous=before)
    assert enabled["plan"]["admission"]==effective
    assert target.is_file()
    _, disabled=begin(new_adapter,"mcp","base",upgrade.digest(enabled))
    assert not target.exists()
    assert transition.read_chain(root)==old_rows+[enabled,disabled]
    with tx.exclusive(root):
        ready=lifecycle.source_snapshot(new_adapter)
    assert ready["profile_history_sha256"]==upgrade.digest(old_rows+[enabled,disabled])
    assert ready["ownership_admission"]==snapshot["admission"]
    assert (root/resources.RECEIPT).read_bytes()==old_config
    assert (adapter.directory/resources.CONFIG).stat().st_ino==old_identity
    assert (root/".install-units.json").read_bytes()==old_units
    assert upgrade.read(root,original)==event
    with pytest.raises(tx.RecoveryRequired,match="retain original"):
        new_adapter.stage_configuration(adapter.directory/resources.CONFIG,
            confirm="MCP_PROFILE_STAGE_CONFIGURATION",expected_admission_sha256=resources.binding(effective))
    # No bridge can be used once its canonical history has changed.
    altered={**event,"execution":{**event["execution"],
        "baseline":{**event["execution"]["baseline"],"grant_state_sha256":"a"*64},
        "terminal":{**event["execution"]["terminal"],"grant_state_sha256":"a"*64}}}
    tx.atomic_json(root/upgrade.RECEIPT,altered)
    with pytest.raises(tx.RecoveryRequired,match="bridge missing"):
        transition.read_chain(root)


def test_optional_overlay_change_rejected_before_version_switch(fixture):
    import install_host
    adapter,state,commands,target,context=fixture
    backend=object.__new__(install_host.McpCapableFreshHost)
    backend.release=adapter.release
    backend.dedicated=False
    candidate=adapter.root/"releases/1.1.0"
    shutil.copytree(adapter.release/"packaging",candidate/"packaging")
    backend._verify_mcp_overlay_compatibility(candidate)
    path=candidate/services.expected_file_paths(dedicated=False,with_mcp=True)[
        ("unit",services.API+".d/"+services.MCP_DROPIN)]
    path.write_text(path.read_text()+"\n# changed optional overlay\n")
    with pytest.raises(tx.RecoveryRequired,match="optional unit bytes"):
        backend._verify_mcp_overlay_compatibility(candidate)
    assert not commands
