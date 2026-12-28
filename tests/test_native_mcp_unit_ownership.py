"""Explicit optional unit inventory, entirely private filesystem."""
import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/native-install/lib"))
import install_service as svc
import install_transaction as tx
import install_upgrade as upgrade

DROPIN = svc.API + ".d/" + svc.MCP_DROPIN
KEY = ("unit", DROPIN)


@pytest.fixture
def private(tmp_path):
    paths = {key: tmp_path / key for key in ("journal", "systemd", "tmpfiles")}
    for path in paths.values():
        path.mkdir()
    return paths.pop("journal"), paths


def opts(paths, dedicated, with_mcp=True):
    return {**paths, "dedicated": dedicated, "with_mcp": with_mcp}


@pytest.mark.parametrize("dedicated", [False, True])
def test_explicit_profile_stage_verify_and_compensate(private, dedicated):
    journal, paths = private
    kw = opts(paths, dedicated)
    expected = svc.expected_files(ROOT, dedicated=dedicated, with_mcp=True)
    assert len(expected) == (11 if dedicated else 8)
    assert KEY not in svc.expected_files(ROOT, dedicated=dedicated)
    assert svc.stage_files(ROOT, journal, **kw)
    receipt = tx.read_json(journal / ".install-units.json")
    assert receipt["runtime_profile"] == "mcp"
    assert len(receipt["directories"]) == (3 if dedicated else 1)
    assert svc.expected_dropins(svc.API, dedicated=dedicated, with_mcp=True) == sorted(
        [str(svc.SYSTEMD / DROPIN)] + ([str(svc.SYSTEMD / (svc.API + ".d/" + svc.DEDICATED_DROPIN))] if dedicated else []))
    assert len(svc.verify_published_files(ROOT, journal, **kw)) == len(expected)
    with pytest.raises(tx.RecoveryRequired, match="profile|identity"):
        svc.verify_published_files(ROOT, journal, **opts(paths, dedicated, False))
    with pytest.raises(tx.RecoveryRequired, match="profile|identity"):
        svc.remove_files(ROOT, journal, **opts(paths, dedicated, False))
    assert svc.remove_files(ROOT, journal, **kw)
    assert not list(paths["systemd"].iterdir())
    assert not list(paths["tmpfiles"].iterdir())
    assert svc.remove_files(ROOT, journal, **kw)


@pytest.mark.parametrize("dedicated", [False, True])
@pytest.mark.parametrize("case", ["foreign", "identical", "profile-drift", "missing"])
def test_optional_ownership_refuses_unowned_changes(private, dedicated, case):
    journal, paths = private
    kw = opts(paths, dedicated)
    svc.stage_files(ROOT, journal, **kw)
    target = paths["systemd"] / DROPIN
    api = paths["systemd"] / svc.API
    if case == "foreign":
        (target.parent / "99-operator.conf").write_text("preserve")
    elif case == "identical":
        replacement = target.with_name("replacement")
        replacement.write_bytes(target.read_bytes())
        replacement.chmod(0o644)
        replacement.replace(target)
    elif case == "profile-drift":
        receipt = tx.read_json(journal / ".install-units.json")
        receipt["runtime_profile"] = "unknown"
        tx.atomic_json(journal / ".install-units.json", receipt)
    elif case == "missing":
        target.unlink()
        with pytest.raises(tx.RecoveryRequired, match="inventory"):
            svc.verify_published_files(ROOT, journal, **kw)
        assert svc.remove_files(ROOT, journal, **kw)
        return
    with pytest.raises(tx.RecoveryRequired):
        svc.verify_published_files(ROOT, journal, **kw)
    with pytest.raises(tx.RecoveryRequired):
        svc.remove_files(ROOT, journal, **kw)
    assert api.is_file() and target.is_file()
    if case == "foreign":
        assert (target.parent / "99-operator.conf").read_text() == "preserve"


@pytest.mark.parametrize("dedicated", [False, True])
def test_optional_missing_unit_repair_and_same_profile_upgrade(private, dedicated, tmp_path):
    journal, paths = private
    kw = opts(paths, dedicated)
    svc.stage_files(ROOT, journal, **kw)
    original = (journal / ".install-units.json").read_bytes()
    target = paths["systemd"] / DROPIN
    target.unlink()
    host_receipt = journal / ".install-host.json"
    state = {"unit_repair": {"status": "PUBLISHING", "files": []}}
    tx.atomic_json(host_receipt, state)
    assert svc.repair_missing_files(ROOT, journal, host_receipt, state, **kw) == 1
    overlay = state["unit_repair"]["files"]
    assert overlay[0]["name"] == DROPIN and overlay[0]["status"] == "PUBLISHED"
    assert (journal / ".install-units.json").read_bytes() == original
    candidate = tmp_path / "candidate"
    shutil.copytree(ROOT / "packaging/native", candidate / "packaging/native")
    path = candidate / svc.expected_file_paths(dedicated=dedicated, with_mcp=True)[KEY]
    path.write_bytes(path.read_bytes() + b"\n# candidate\n")
    changes = upgrade.unit_transition(ROOT, candidate, dedicated=dedicated, with_mcp=True)
    assert len(changes) == 1 and changes[0]["name"] == DROPIN
    assert not upgrade.unit_transition(ROOT, candidate, dedicated=dedicated)
    transitions = {}
    def record(row):
        transitions[row["key"]] = dict(row)
    assert svc.apply_upgrade_files(ROOT, candidate, journal, replacements=overlay,
        expected_changes=changes, record=record, **kw)
    rows = list(transitions.values())
    assert len(rows) == 1 and rows[0]["status"] == "PUBLISHED"
    assert target.read_bytes() == path.read_bytes()
    assert len(svc.verify_upgrade_files(ROOT, candidate, journal, replacements=overlay,
        transitions=rows, **kw)) == (11 if dedicated else 8)
    with pytest.raises(tx.RecoveryRequired):
        svc.verify_upgrade_files(ROOT, candidate, journal, replacements=overlay,
            transitions=[], **kw)
    restored = upgrade.revert_owned_file(target, rows[0],
        svc.expected_files(ROOT, dedicated=dedicated, with_mcp=True)[KEY], record=lambda row: None)
    assert restored["sha256"] == svc.expected_file_digests(ROOT, dedicated=dedicated, with_mcp=True)[KEY]
    assert (journal / ".install-units.json").read_bytes() == original


def test_base_receipt_stays_unchanged_and_cannot_be_relabelled(private):
    journal, paths = private
    kw = opts(paths, False, False)
    svc.stage_files(ROOT, journal, **kw)
    receipt = json.loads((journal / ".install-units.json").read_text())
    assert set(receipt) == {"schema_version", "dedicated", "files", "directories"}
    assert not (paths["systemd"] / DROPIN).exists()
    with pytest.raises(tx.RecoveryRequired):
        svc.verify_published_files(ROOT, journal, **opts(paths, False))
    with pytest.raises(ValueError, match="boolean"):
        svc.expected_file_paths(dedicated=False, with_mcp="true")


@pytest.mark.parametrize("dedicated", [False, True])
def test_partial_optional_publication_compensates_without_adopting_foreign(private, dedicated, monkeypatch):
    journal, paths = private
    kw = opts(paths, dedicated)
    original = svc.publish
    def interrupt(path, data, receipt, receipt_path, row):
        original(path, data, receipt, receipt_path, row)
        if row["name"] == DROPIN:
            raise RuntimeError("injected")
    monkeypatch.setattr(svc, "publish", interrupt)
    with pytest.raises(RuntimeError, match="injected"):
        svc.stage_files(ROOT, journal, **kw)
    receipt = tx.read_json(journal / ".install-units.json")
    assert receipt["files"][-1]["name"] == DROPIN
    assert svc.remove_files(ROOT, journal, **kw)
    assert not list(paths["systemd"].iterdir())


def test_optional_refuses_preexisting_api_dropin_directory(private):
    journal, paths = private
    folder = paths["systemd"] / (svc.API + ".d")
    folder.mkdir()
    target = folder / svc.MCP_DROPIN
    target.write_bytes(svc.expected_files(ROOT, dedicated=False, with_mcp=True)[KEY])
    with pytest.raises(FileExistsError):
        svc.stage_files(ROOT, journal, **opts(paths, False))
    assert target.is_file()
    assert not list(journal.iterdir())
