"""Private filesystem and loaded-profile observation; no systemd effects."""
import hashlib
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/native-install/lib"))
import install_mcp_resources as resources
import install_service as services
import install_transaction as tx


@pytest.fixture
def private(tmp_path):
    directory, journal, systemd, tmpfiles = (tmp_path / name for name in
                                             ("etc", "journal", "systemd", "tmpfiles"))
    for path in (directory, journal, systemd, tmpfiles):
        path.mkdir(mode=0o700)
    source = tmp_path / "operator.json"
    source.write_text('{"enabled":true}')
    source.chmod(0o600)
    evidence = {key: "a"*64 for key in resources.DIGESTS}
    evidence.update(configuration_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                    runtime_profile="mcp", installation_authorized=False,
                    issuer="https://control.example:18443", catalog="fixture", role="fixture",
                    revision="fixture_head", database_oid=42, server_version=160016, schema_version=1)
    options = dict(directory_identity=resources.identity(directory.stat()), service_gid=directory.stat().st_gid)
    return directory, journal, source, evidence, options, dict(systemd=systemd, tmpfiles=tmpfiles)


@pytest.mark.parametrize("dedicated", [False, True])
def test_owned_config_and_effective_unit_projection(private, dedicated):
    directory, journal, source, evidence, options, paths = private
    row = resources.publish(directory, journal, source, evidence, **options)
    assert row["status"] == "PUBLISHED"
    assert (directory / resources.CONFIG).read_bytes() == source.read_bytes()
    assert (directory / resources.CONFIG).stat().st_mode & 0o777 == 0o640
    assert "enabled" not in (journal / resources.RECEIPT).read_text()
    assert resources.inspect(directory, journal, evidence, **options) == row
    services.stage_files(ROOT, journal, dedicated=dedicated, with_mcp=True, **paths)
    result = resources.effective_resources(ROOT, directory, journal, evidence, dedicated=dedicated,
                                          **paths, **options)
    assert result["installation_authorized"] is False
    assert len(result["unit_paths"]) == (11 if dedicated else 8)
    assert result["configuration"] == row
    with pytest.raises(tx.RecoveryRequired):
        resources.publish(directory, journal, source, evidence, **options)
    removed = resources.remove_owned(directory, journal, evidence, **options)
    assert removed["status"] == "REMOVED"
    assert not (directory / resources.CONFIG).exists()
    assert resources.remove_owned(directory, journal, evidence, **options) == removed
    assert source.exists()
    assert (paths["systemd"] / services.API).exists()


@pytest.mark.parametrize("case", ["foreign", "identical", "modified", "wrong-admission",
                                   "bad-directory", "missing", "hardlink", "symlink", "bad-mode"])
def test_foreign_or_drifted_configuration_is_preserved(private, case):
    directory, journal, source, evidence, options, paths = private
    target = directory / resources.CONFIG
    if case == "foreign":
        target.write_bytes(source.read_bytes())
        with pytest.raises(tx.RecoveryRequired):
            resources.publish(directory, journal, source, evidence, **options)
        assert target.read_bytes() == source.read_bytes()
        assert not (journal / resources.RECEIPT).exists()
        return
    resources.publish(directory, journal, source, evidence, **options)
    if case == "identical":
        replacement = directory / "replacement"
        replacement.write_bytes(target.read_bytes())
        replacement.chmod(0o640)
        replacement.replace(target)
    elif case == "modified":
        target.write_text("foreign")
    elif case == "wrong-admission":
        evidence["plan_sha256"] = "b"*64
    elif case == "bad-directory":
        options["directory_identity"]["inode"] += 1
    elif case == "missing":
        target.unlink()
    elif case == "hardlink":
        import os
        os.link(target, directory / "second")
    elif case == "symlink":
        target.unlink()
        target.symlink_to(source)
    elif case == "bad-mode":
        target.chmod(0o644)
    before = target.lstat() if target.exists() or target.is_symlink() else None
    with pytest.raises((ValueError, OSError, tx.RecoveryRequired)):
        resources.inspect(directory, journal, evidence, **options)
    with pytest.raises((ValueError, OSError, tx.RecoveryRequired)):
        resources.remove_owned(directory, journal, evidence, **options)
    assert (target.lstat().st_ino if before else None) == (before.st_ino if before else None)
    assert source.exists()


@pytest.mark.parametrize("point", ["before-rename", "after-rename", "after-remove-intent"])
def test_interrupted_owned_publication_and_removal(private, monkeypatch, point):
    directory, journal, source, evidence, options, paths = private
    target = directory / resources.CONFIG
    original = tx.atomic_json
    if point == "before-rename":
        def fail(*args, **kw):
            raise OSError("injected")
        rename = tx.rename_noreplace
        monkeypatch.setattr(tx, "rename_noreplace", lambda a,b: fail() if b == target else rename(a,b))
    elif point == "after-rename":
        def fail(path, row, **kw):
            if row.get("status") == "PUBLISHED":
                raise OSError("injected")
            return original(path, row, **kw)
        monkeypatch.setattr(tx, "atomic_json", fail)
    else:
        resources.publish(directory, journal, source, evidence, **options)
        row = tx.read_json(journal / resources.RECEIPT)
        row["status"] = "REMOVING"
        original(journal / resources.RECEIPT, row)
        target.unlink()
        assert resources.remove_owned(directory, journal, evidence, **options)["status"] == "REMOVED"
        return
    with pytest.raises(OSError):
        resources.publish(directory, journal, source, evidence, **options)
    monkeypatch.undo()
    if point == "before-rename":
        assert not target.exists()
        with pytest.raises(OSError):
            resources.reconcile_publication(directory, journal, evidence, **options)
        assert resources.remove_owned(directory, journal, evidence, **options)["status"] == "REMOVED"
    else:
        assert resources.reconcile_publication(directory, journal, evidence, **options)["status"] == "PUBLISHED"


@pytest.mark.parametrize("dedicated", [False, True])
def test_loaded_optional_profile_observation_without_activation(dedicated):
    commands = []
    def run(*args, **kw):
        commands.append(args)
        unit = args[-1]
        row = dict(LoadState="loaded", ActiveState="inactive" if unit == services.MIGRATE else "active",
                   SubState="dead" if unit == services.MIGRATE else "running",
                   FragmentPath=str(services.SYSTEMD / unit),
                   DropInPaths=" ".join(services.expected_dropins(unit, dedicated=dedicated, with_mcp=True)),
                   NeedDaemonReload="no", Job="", UnitFileState="enabled" if unit == services.TARGET else "static")
        return SimpleNamespace(returncode=0, stdout="\n".join(f"{k}={v}" for k,v in row.items()))
    path = services.ROOT / "releases/1.0.0"
    optional = services.NativeServices(path, dedicated=dedicated, with_mcp=True, run=run)
    assert optional.maintenance_snapshot()[services.SCHEDULER] == "active"
    base = services.NativeServices(path, dedicated=dedicated, run=run)
    with pytest.raises(tx.RecoveryRequired):
        base.maintenance_snapshot()
    before = len(commands)
    for method in (optional.stage, optional.activate, optional.unstage):
        with pytest.raises(tx.RecoveryRequired):
            method()
    assert len(commands) == before
    assert all(command[1] == "show" for command in commands)


def test_scheduler_continuity_is_process_identity_not_active_state():
    commands = []
    state = dict(api_active=True, scheduler_pid="123", invocation="a"*32, start="456")
    def run(*args, **kw):
        commands.append(args)
        unit = args[-1]
        active = unit not in (services.MIGRATE,) and (unit != services.API or state["api_active"])
        row = dict(LoadState="loaded", ActiveState="active" if active else "inactive",
                   SubState="running" if active else "dead", FragmentPath=str(services.SYSTEMD / unit),
                   DropInPaths=" ".join(services.expected_dropins(unit, dedicated=False, with_mcp=True)),
                   NeedDaemonReload="no", Job="", UnitFileState="enabled" if unit == services.TARGET else "static",
                   MainPID=state["scheduler_pid"], InvocationID=state["invocation"],
                   ExecMainStartTimestampMonotonic=state["start"])
        return SimpleNamespace(returncode=0, stdout="\n".join(f"{k}={v}" for k,v in row.items()))
    adapter = services.NativeServices(services.ROOT / "releases/1.0.0", dedicated=False, with_mcp=True, run=run)
    baseline = adapter.profile_runtime_snapshot(api_active=True)
    state["api_active"] = False
    assert adapter.verify_profile_runtime_continuity(baseline, api_active=False) == baseline
    state["api_active"] = True
    assert adapter.verify_profile_runtime_continuity(baseline, api_active=True) == baseline
    state["invocation"] = "b"*32
    with pytest.raises(tx.RecoveryRequired, match="scheduler process changed"):
        adapter.verify_profile_runtime_continuity(baseline, api_active=True)
    assert all(command[1] == "show" for command in commands)


@pytest.mark.parametrize("name", ["receipt", "config"])
def test_base_host_refuses_optional_resource_state(private, monkeypatch, name):
    import install_host as host
    directory, journal, source, evidence, options, paths = private
    monkeypatch.setattr(host, "ROOT", journal)
    monkeypatch.setattr(host, "ETC", directory)
    monkeypatch.setattr(host.os, "geteuid", lambda: 0)
    target = journal / resources.RECEIPT if name == "receipt" else directory / resources.CONFIG
    target.write_text("preserve")
    doc = {"version": "1.0.0", "artifact_sha256": "a"*64}
    with pytest.raises(tx.RecoveryRequired, match="profile lifecycle reconciliation"):
        host.FreshHost(journal, journal, doc, {"mode": "dedicated"}, {})
    assert target.read_text() == "preserve"


@pytest.mark.parametrize("dedicated", [False, True])
def test_base_receipt_overlay_enable_disable_reenable(private, dedicated):
    directory, journal, source, evidence, options, paths = private
    resources.publish(directory, journal, source, evidence, **options)
    services.stage_files(ROOT, journal, dedicated=dedicated, **paths)
    base_receipt = (journal / ".install-units.json").read_bytes()
    kwargs = dict(**options, **paths, dedicated=dedicated)
    before = resources.dropin_projection(ROOT, directory, journal, evidence, enabled=False, **kwargs)
    enabled = resources.change_dropin(ROOT, directory, journal, evidence, enable=True, **kwargs)
    assert enabled["profile"] == "mcp"
    assert resources.change_dropin(ROOT, directory, journal, evidence, enable=False, **kwargs) == before
    assert resources.change_dropin(ROOT, directory, journal, evidence, enable=True, **kwargs) == enabled
    assert (journal / ".install-units.json").read_bytes() == base_receipt
    assert (directory / resources.CONFIG).read_bytes() == source.read_bytes()
    target = paths["systemd"] / (services.API + ".d") / services.MCP_DROPIN
    foreign = target.with_name("foreign")
    foreign.write_bytes(target.read_bytes())
    foreign.chmod(0o644)
    foreign.replace(target)
    with pytest.raises(tx.RecoveryRequired, match="ownership"):
        resources.change_dropin(ROOT, directory, journal, evidence, enable=False, **kwargs)
    assert target.exists()


@pytest.mark.parametrize("enable,after", [(True, False), (True, True), (False, False), (False, True)])
def test_dropin_interrupted_intent_reconciles_without_replay(private, monkeypatch, enable, after):
    directory, journal, source, evidence, options, paths = private
    resources.publish(directory, journal, source, evidence, **options)
    services.stage_files(ROOT, journal, dedicated=True, **paths)
    kwargs = dict(**options, **paths, dedicated=True)
    if not enable:
        resources.change_dropin(ROOT, directory, journal, evidence, enable=True, **kwargs)
    target = paths["systemd"] / (services.API + ".d") / services.MCP_DROPIN
    original = tx.atomic_json
    rename = tx.rename_noreplace
    unlink = Path.unlink
    if after:
        def interrupt(path, row, **kw):
            if path.name == resources.DROPIN_RECEIPT and row.get("status") == ("ENABLED" if enable else "DISABLED"):
                if enable or row["file_identity"] is None:
                    # For initial enable the DISABLED directory checkpoint is not interrupted.
                    raise OSError("fixture interruption after file effect")
            return original(path, row, **kw)
        monkeypatch.setattr(tx, "atomic_json", interrupt)
    elif enable:
        def interrupt_rename(a, b):
            if b == target:
                raise OSError("fixture interruption before publication")
            return rename(a, b)
        monkeypatch.setattr(tx, "rename_noreplace", interrupt_rename)
    else:
        def interrupt_unlink(self, *args, **kw):
            if self == target:
                raise OSError("fixture interruption before removal")
            return unlink(self, *args, **kw)
        monkeypatch.setattr(Path, "unlink", interrupt_unlink)
    with pytest.raises(OSError):
        resources.change_dropin(ROOT, directory, journal, evidence, enable=enable, **kwargs)
    monkeypatch.undo()
    before = target.lstat() if target.exists() else None
    projected = resources.reconcile_dropin(ROOT, directory, journal, evidence, **kwargs)
    expected_enabled = enable if after else not enable
    assert projected["profile"] == ("mcp" if expected_enabled else "base")
    assert (target.lstat().st_ino if target.exists() else None) == (before.st_ino if before else None)
    assert resources.reconcile_dropin(ROOT, directory, journal, evidence, **kwargs) == projected
    assert (directory / resources.CONFIG).exists()
