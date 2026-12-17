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
