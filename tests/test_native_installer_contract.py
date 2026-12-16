"""Native installer durable transaction contract; private filesystem only."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/native-install/lib"))
import install_transaction as tx

IDENTITY = dict(version="1.0.0", digest="a" * 64, mode="dedicated", plan_digest="b" * 64)


def fixture_steps(root, *, fail=None, interrupted=None, compensation_fail=None):
    events = []
    def make(name):
        resource = root / ("owned-" + name)
        def apply():
            state = tx.read_json(root / ".install-transaction.json")
            assert state["phases"][-1] == {"name": name, "status": "APPLYING"}
            assert not resource.exists()
            resource.write_text(name)
            events.append(("apply", name))
            if name == interrupted:
                raise KeyboardInterrupt()
            if name == fail:
                raise RuntimeError("injected partial effect")
            return resource.read_text() == name
        def compensate():
            state = tx.read_json(root / ".install-transaction.json")
            assert state["status"] == "ROLLING_BACK"
            events.append(("undo", name))
            if name == compensation_fail:
                return False
            if resource.exists():
                assert resource.read_text() == name
                resource.unlink()
            return not resource.exists()
        return tx.Step(name, apply, compensate)
    return [make(name) for name in tx.PHASES], events


def test_success_records_all_phases_and_refuses_implicit_replay(tmp_path):
    steps, events = fixture_steps(tmp_path)
    assert tx.execute(tmp_path, **IDENTITY, steps=steps) == 0
    state = tx.read_json(tmp_path / ".install-transaction.json")
    assert state["status"] == "COMMITTED"
    assert state["phases"] == [{"name": name, "status": "APPLIED"} for name in tx.PHASES]
    assert events == [("apply", name) for name in tx.PHASES]
    with pytest.raises(tx.RecoveryRequired):
        tx.execute(tmp_path, **IDENTITY, steps=steps)
    with pytest.raises(tx.RecoveryRequired):
        tx.recover(tmp_path, **IDENTITY, steps=steps)


@pytest.mark.parametrize("phase", tx.PHASES)
def test_partial_effect_failure_compensates_every_begun_phase(tmp_path, phase):
    unrelated = tmp_path / "operator-data"
    unrelated.write_text("preserve")
    steps, events = fixture_steps(tmp_path, fail=phase)
    assert tx.execute(tmp_path, **IDENTITY, steps=steps) == 5
    begun = tx.PHASES[:tx.PHASES.index(phase)+1]
    assert events == [("apply", n) for n in begun] + [("undo", n) for n in reversed(begun)]
    state = tx.read_json(tmp_path / ".install-transaction.json")
    assert state["status"] == "ROLLED_BACK"
    assert all(row["status"] == "RESTORED" for row in state["phases"])
    assert not list(tmp_path.glob("owned-*"))
    assert unrelated.read_text() == "preserve"


def test_compensation_failure_stops_and_preserves_dependency_evidence(tmp_path):
    steps, events = fixture_steps(tmp_path, fail="activation", compensation_fail="activation")
    assert tx.execute(tmp_path, **IDENTITY, steps=steps) == 6
    state = tx.read_json(tmp_path / ".install-transaction.json")
    assert state["status"] == "RECOVERY_REQUIRED"
    assert events[-1] == ("undo", "activation")
    assert (tmp_path / "owned-release").is_file()
    with pytest.raises(tx.RecoveryRequired):
        tx.execute(tmp_path, **IDENTITY, steps=steps)
    steps, _ = fixture_steps(tmp_path)
    assert tx.recover(tmp_path, **IDENTITY, steps=steps) == 5
    assert not list(tmp_path.glob("owned-*"))


def test_interrupted_apply_is_not_replayed_and_requires_exact_identity(tmp_path):
    steps, events = fixture_steps(tmp_path, interrupted="database")
    with pytest.raises(KeyboardInterrupt):
        tx.execute(tmp_path, **IDENTITY, steps=steps)
    state = tx.read_json(tmp_path / ".install-transaction.json")
    assert state["status"] == "INSTALLING"
    assert state["phases"][-1] == {"name": "database", "status": "APPLYING"}
    with pytest.raises(tx.RecoveryRequired):
        tx.execute(tmp_path, **IDENTITY, steps=steps)
    with pytest.raises(tx.RecoveryRequired):
        tx.recover(tmp_path, **{**IDENTITY, "version": "1.0.1"}, steps=steps)
    with pytest.raises(tx.RecoveryRequired):
        tx.recover(tmp_path, **{**IDENTITY, "plan_digest": "c" * 64}, steps=steps)
    assert tx.recover(tmp_path, **IDENTITY, steps=steps) == 5
    assert not list(tmp_path.glob("owned-*"))


def test_exclusive_lock_and_symlink_journal_refusal(tmp_path):
    steps, _ = fixture_steps(tmp_path)
    with tx.exclusive(tmp_path):
        with pytest.raises(tx.RecoveryRequired, match="active"):
            tx.execute(tmp_path, **IDENTITY, steps=steps)
    external = tmp_path / "external"
    external.write_text("preserve")
    (tmp_path / ".install-transaction.json").symlink_to(external)
    with pytest.raises(tx.RecoveryRequired):
        tx.execute(tmp_path, **IDENTITY, steps=steps)
    assert external.read_text() == "preserve"


def test_current_switch_only_exact_release_and_reverse(tmp_path):
    releases = tmp_path / "releases"
    releases.mkdir()
    for version in ("1.0.0", "1.0.1"):
        (releases / version).mkdir()
        (releases / version / "marker").write_text(version)
    with tx.exclusive(tmp_path):
        assert tx.switch_current(tmp_path, expected=None, target="releases/1.0.0")
        assert (tmp_path / "current/marker").read_text() == "1.0.0"
        with pytest.raises(tx.RecoveryRequired):
            tx.switch_current(tmp_path, expected=None, target="releases/1.0.1")
        assert tx.switch_current(tmp_path, expected="releases/1.0.0", target="releases/1.0.1")
        assert tx.switch_current(tmp_path, expected="releases/1.0.1", target="releases/1.0.0")
        assert tx.switch_current(tmp_path, expected="releases/1.0.0", target=None)
    assert not (tmp_path / "current").exists()
    assert (releases / "1.0.0/marker").read_text() == "1.0.0"
    assert (releases / "1.0.1/marker").read_text() == "1.0.1"


def test_current_refuses_nonproduct_target(tmp_path):
    current = tmp_path / "current"
    current.symlink_to("/etc")
    with tx.exclusive(tmp_path):
        with pytest.raises(tx.RecoveryRequired):
            tx.switch_current(tmp_path, expected=None, target=None)
    assert current.readlink() == Path("/etc")



def load_plan():
    import importlib.util
    path = ROOT / "scripts/native-install/lib/install-plan.py"
    spec = importlib.util.spec_from_file_location("install_plan", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_port_admission_reuses_signed_product_contract_and_checks_all_owners():
    module = load_plan()
    reserved = module.reserved_ports(ROOT)
    assert {5432, 55432, 8000, 8080, 8099, 5514} <= reserved
    listeners = module.parse_listeners(
        'LISTEN 0 511 127.0.0.1:18080 0.0.0.0:* users:(("nginx",pid=12,fd=7))\n'
        'LISTEN 0 511 [::]:18443 [::]:* users:(("nginx",pid=12,fd=8))\n'
        'LISTEN 0 511 127.0.0.1:55100 0.0.0.0:* users:(("other",pid=19,fd=7))\n'
        'LISTEN 0 511 127.0.0.1:55101 0.0.0.0:*\n')
    args = dict(http=18080, https=18443, pg=55433, name="control.example.invalid",
                reserved=reserved, listeners=listeners, cluster_ports=set())
    assert module.check_ports(**args) == [18080, 18443]
    for changed in ({"name": "_"}, {"http": 8000}, {"http": 55100}, {"http": 55101},
                    {"https": 18080}, {"pg": 18000}, {"cluster_ports": {55433}},
                    {"name": "bad;directive"}, {"listeners": {18000: [{"nginx"}]}},
                    {"listeners": {18080: [{"nginx", "other"}]}}):
        with pytest.raises(ValueError):
            module.check_ports(**{**args, **changed})


def test_install_public_cli_help_unknown_and_fail_closed(tmp_path):
    import subprocess
    script = ROOT / "scripts/native-install/install.sh"
    args = ["bash", str(script)]
    assert subprocess.run(args+["--help"], capture_output=True).returncode == 0
    assert subprocess.run(args+["--unknown"], capture_output=True).returncode == 2
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    key = tmp_path / "outside.pem"
    key.write_text("not a key")
    opts = ["--bundle", str(bundle), "--trusted-public-key", str(key),
            "--expected-public-key-sha256", "a"*64, "--expected-publisher", "fixture"]
    before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    result = subprocess.run(args+opts, capture_output=True, text=True)
    assert result.returncode == 3 and "REFUSED" in result.stderr
    result = subprocess.run(args+opts+["--dry-run"], capture_output=True, text=True)
    assert result.returncode == 4 and "no host changes" in result.stderr
    assert before == sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))


def test_install_plan_admits_only_exact_bundle_names(tmp_path):
    module = load_plan()
    archive = tmp_path / "datarelay-control-native-1.0.0-noble-amd64.tar.gz"
    archive.touch()
    assert module.package_files(tmp_path) == (
        archive, tmp_path / "datarelay-control-native-1.0.0-noble-amd64.manifest.json",
        tmp_path / "datarelay-control-native-1.0.0-noble-amd64.manifest.json.sig")
    (tmp_path / "datarelay-control-native-2.0.0-noble-amd64.tar.gz").touch()
    with pytest.raises(ValueError):
        module.package_files(tmp_path)
