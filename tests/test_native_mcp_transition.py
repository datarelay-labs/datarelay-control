"""Durable profile orchestration against isolated resources and service models."""
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/native-install/lib"))
import install_mcp_transition as transition
import install_mcp_resources as resources
import install_service as services
import install_transaction as tx
import install_upgrade as upgrade

BASELINE = {"MainPID": "123", "InvocationID": "a"*32, "ExecMainStartTimestampMonotonic": "456"}


@pytest.fixture
def scenario(tmp_path):
    original = {"version": "1.0.0", "artifact_sha256": "a"*64, "mode": "external",
                "plan_sha256": "b"*64, "revision": "fixture_head"}
    history = transition.history_binding(original, [], current="releases/1.0.0",
                                          release_tree_sha256="c"*64, revision="fixture_head")
    admission = {key: "d"*64 for key in resources.DIGESTS}
    admission.update(runtime_profile="mcp", installation_authorized=False, artifact_sha256="a"*64,
                     release_tree_sha256="c"*64, revision="fixture_head", database_oid=42,
                     schema_version=1, server_version=160016, issuer="https://control.example",
                     catalog="fixture", role="fixture")
    plan = {"source": "base", "target": "mcp", "history": history,
            "admission": admission, "admission_sha256": resources.binding(admission),
            "source_resources_sha256": "e"*64, "target_resources_sha256": "f"*64}
    state = {"resource_profile": "base", "loaded_profile": "base", "api_active": True,
             "scheduler": dict(BASELINE), "history": history, "admission_sha256": plan["admission_sha256"],
             "resources_sha256": plan["source_resources_sha256"], "health": True}
    calls = []
    def effect(phase, **change):
        def apply():
            row = tx.read_json(tmp_path / transition.RECEIPT)
            assert row["phase"] == phase and row["status"] == "RUNNING"
            calls.append(phase)
            state.update(change)
            return True
        return apply
    effects = {"STOP_API": effect("STOP_API", api_active=False, health=False),
               "CHANGE_RESOURCES": effect("CHANGE_RESOURCES", resource_profile="mcp",
                                            resources_sha256=plan["target_resources_sha256"]),
               "RELOAD_UNITS": effect("RELOAD_UNITS", loaded_profile="mcp"),
               "START_API": effect("START_API", api_active=True, health=True)}
    def run(**overrides):
        options = dict(confirm="MCP_PROFILE_TRANSITION", expected_plan_sha256=upgrade.digest(plan),
                       admit=lambda: plan, observe=lambda: dict(state), effects=effects)
        return transition.execute(tmp_path, plan, **(options | overrides))
    def reconcile(**overrides):
        row = tx.read_json(tmp_path / transition.RECEIPT)
        options = dict(confirm="MCP_PROFILE_RECONCILE", expected_receipt_sha256=upgrade.digest(row),
                       observe=lambda: dict(state))
        return transition.reconcile(tmp_path, plan, **(options | overrides))
    return original, plan, state, effects, calls, run, reconcile


def test_complete_durable_transition(scenario):
    original, plan, state, effects, calls, run, reconcile = scenario
    row = run()
    assert row["status"] == "COMMITTED" and row["completed"] == list(transition.PHASES)
    assert calls == list(transition.PHASES[:-1])
    assert reconcile() == row
    with pytest.raises(tx.RecoveryRequired):
        run()
    assert calls == list(transition.PHASES[:-1])


@pytest.mark.parametrize("phase", transition.PHASES[:-1])
@pytest.mark.parametrize("after_effect", [False, True])
def test_uncertain_effect_never_replayed(scenario, phase, after_effect):
    original, plan, state, effects, calls, run, reconcile = scenario
    prior = effects[phase]
    def fail():
        if after_effect:
            prior()
        raise OSError("private fault injection")
    effects[phase] = fail
    with pytest.raises(OSError):
        run()
    expected = list(transition.PHASES[:transition.PHASES.index(phase)+int(after_effect)])
    assert calls == expected
    if phase == "STOP_API" and not after_effect:
        assert reconcile()["status"] == "ROLLED_BACK"
    elif phase == "START_API" and after_effect:
        assert reconcile()["status"] == "COMMITTED"
    else:
        with pytest.raises(tx.RecoveryRequired):
            reconcile()
    with pytest.raises(tx.RecoveryRequired):
        run()
    assert calls == expected


@pytest.mark.parametrize("key,value", [
    ("scheduler", {**BASELINE, "InvocationID": "b"*32}),
    ("history", {}), ("admission_sha256", "0"*64), ("resources_sha256", "0"*64),
    ("loaded_profile", "base"), ("health", False)])
def test_target_verification_cannot_be_replaced_by_callback_success(scenario, key, value):
    original, plan, state, effects, calls, run, reconcile = scenario
    apply = effects["START_API"]
    def drift():
        apply()
        state[key] = value
        return True
    effects["START_API"] = drift
    with pytest.raises(tx.RecoveryRequired):
        run()
    with pytest.raises(tx.RecoveryRequired):
        reconcile()


def test_stale_admission_and_confirmation_refuse_before_effect(scenario):
    original, plan, state, effects, calls, run, reconcile = scenario
    with pytest.raises(ValueError):
        run(confirm="yes")
    with pytest.raises(tx.RecoveryRequired):
        run(admit=lambda: {})
    with pytest.raises(ValueError):
        run(expected_plan_sha256="0"*64)
    assert not calls


def test_history_and_admission_bound_to_same_release(scenario):
    original, plan, state, effects, calls, run, reconcile = scenario
    with pytest.raises(tx.RecoveryRequired):
        transition.history_binding(original, [], current="releases/2.0.0",
                                   release_tree_sha256="c"*64, revision="fixture_head")
    with pytest.raises(tx.RecoveryRequired):
        transition.history_binding(original, [], current="releases/1.0.0",
                                   release_tree_sha256="c"*64, revision="other")
    plan["admission"]["artifact_sha256"] = "9"*64
    plan["admission_sha256"] = resources.binding(plan["admission"])
    with pytest.raises(ValueError, match="admission differs"):
        run()
    assert not calls


def test_api_only_commands_and_scheduler_continuity():
    state = {"profile": False, "api": True, "reload": False, "propagate": False}
    commands = []
    path = services.ROOT / "releases/1.0.0"
    def run(*args, **kw):
        commands.append(args)
        action, unit = args[1], args[-1]
        if action == "stop":
            assert unit == services.API
            state["api"] = False
        elif action == "start":
            assert unit == services.API
            state["api"] = True
        elif action == "daemon-reload":
            state.update(profile=not state["profile"], reload=False)
        else:
            assert action == "show"
            fields = next(a for a in args if a.startswith("--property=")).split("=",1)[1].split(",")
            active = (unit in (services.TARGET, services.SCHEDULER) or
                      unit == services.API and state["api"] or unit == "network-online.target")
            values = {**BASELINE, "LoadState": "loaded", "ActiveState": "active" if active else "inactive",
                      "SubState": "running" if active else "dead", "FragmentPath": str(services.SYSTEMD / unit),
                      "DropInPaths": " ".join(services.expected_dropins(unit, dedicated=False, with_mcp=state["profile"])),
                      "NeedDaemonReload": "yes" if state["reload"] else "no", "Job": "",
                      "UnitFileState": "enabled" if unit == services.TARGET else "static",
                      "ConsistsOf": services.SCHEDULER if state["propagate"] else "",
                      "Wants": "network-online.target", "PrivateTmp": "yes"}
            return SimpleNamespace(returncode=0, stdout="\n".join(f"{k}={values.get(k,'')}" for k in fields))
        return SimpleNamespace(returncode=0, stdout="")
    base = services.NativeServices(path, dedicated=False, run=run)
    mcp = services.NativeServices(path, dedicated=False, with_mcp=True, run=run)
    baseline = base.profile_runtime_snapshot(api_active=True)
    state["propagate"] = True
    with pytest.raises(tx.RecoveryRequired, match="propagation"):
        base.profile_stop_api(baseline)
    assert not any(c[1] == "stop" for c in commands)
    state["propagate"] = False
    for source, target in ((base, mcp), (mcp, base)):
        assert source.profile_stop_api(baseline)
        state["reload"] = True
        assert source.profile_reload_to(target, baseline)
        assert target.profile_start_api(baseline)
    assert [c[1:] for c in commands if c[1] != "show"] == [
        ("stop", "--job-mode=fail", services.API), ("daemon-reload",),
        ("start", "--job-mode=fail", services.API)]*2
    assert state["profile"] is False and state["api"] is True


def test_successor_reverse_and_history_integrity(scenario, tmp_path):
    original, plan, state, effects, calls, run, reconcile = scenario
    first = run()
    reverse = {**plan, "source": "mcp", "target": "base",
               "source_resources_sha256": plan["target_resources_sha256"],
               "target_resources_sha256": plan["source_resources_sha256"]}
    def change(**fields):
        def apply():
            state.update(fields)
            return True
        return apply
    reverse_effects = {"STOP_API": change(api_active=False, health=False),
                       "CHANGE_RESOURCES": change(resource_profile="base", resources_sha256=reverse["target_resources_sha256"]),
                       "RELOAD_UNITS": change(loaded_profile="base"),
                       "START_API": change(api_active=True, health=True)}
    kwargs = dict(confirm="MCP_PROFILE_TRANSITION", expected_plan_sha256=upgrade.digest(reverse),
                  admit=lambda: reverse, observe=lambda: dict(state), effects=reverse_effects)
    with pytest.raises(tx.RecoveryRequired):
        transition.execute(tmp_path, reverse, **kwargs)
    second = transition.execute(tmp_path, reverse, expected_previous_sha256=upgrade.digest(first), **kwargs)
    assert second["status"] == "COMMITTED"
    assert transition.read_chain(tmp_path) == [first, second]
    assert state["loaded_profile"] == "base"
    archive = transition.archive_path(tmp_path, upgrade.digest(first))
    bad = tx.read_json(archive)
    bad["phase"] = "RESTORED"
    tx.atomic_json(archive, bad)
    with pytest.raises(tx.RecoveryRequired, match="digest"):
        transition.read_chain(tmp_path)
