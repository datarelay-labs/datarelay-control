"""Concrete fresh native unit installation and lifecycle operations.

The host installer owns the exclusive transaction lock, authenticated bundle,
fresh-host admission and the service account. This module only manages the
enumerated product units/drop-ins, not arbitrary unit names. Its private
receipt is written before file publication to identify partial installation.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import subprocess
import tempfile

from install_transaction import atomic_json, read_json, protected_dir, sync_dir
from install_transaction import current_target, switch_current, RecoveryRequired

API = "datarelay-control-api.service"
SCHEDULER = "datarelay-control-scheduler.service"
MIGRATE = "datarelay-control-migrate.service"
TARGET = "datarelay-control.target"
UNITS = (API, SCHEDULER, MIGRATE, TARGET)
# The nginx apply watcher is not installed/activated until its privileged
# runtime adapter is qualified. Initial nginx setup is a separate phase.
TMPFILES = "datarelay-control.conf"
SYSTEMD = Path("/etc/systemd/system")
TMPFILES_DIR = Path("/etc/tmpfiles.d")
ROOT = Path("/opt/datarelay-control")


def expected_files(release, *, dedicated):
    source = release / "packaging/native"
    files = {("unit", name): (source / "systemd" / name).read_bytes() for name in UNITS}
    if dedicated:
        dropin = (source / "systemd/dedicated-postgres.conf").read_bytes()
        for name in (API, SCHEDULER, MIGRATE):
            files[("unit", name + ".d/50-dedicated-postgres.conf")] = dropin
    files[("tmpfiles", TMPFILES)] = (source / "tmpfiles" / TMPFILES).read_bytes()
    return files


def checked_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o644 or info.st_nlink != 1):
            raise RecoveryRequired("unexpected managed unit identity or mode")
        data = stream.read(262145)
    if len(data) > 262144:
        raise RecoveryRequired("oversized managed unit")
    return info, hashlib.sha256(data).hexdigest()


def publish(path, data, receipt, receipt_path, row):
    # Create the inode in the same directory, record its identity before
    # publication, then atomically link without replacing an existing file.
    fd, name = tempfile.mkstemp(prefix=".datarelay-unit-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            info = os.fstat(stream.fileno())
        row.update(device=info.st_dev, inode=info.st_ino, status="PUBLISHING")
        atomic_json(receipt_path, receipt)
        os.link(temporary, path, follow_symlinks=False)
        temporary.unlink()
        sync_dir(path.parent)
        row["status"] = "PUBLISHED"
        atomic_json(receipt_path, receipt)
    finally:
        temporary.unlink(missing_ok=True)


def stage_files(release, journal_root, *, dedicated, systemd=SYSTEMD, tmpfiles=TMPFILES_DIR):
    """Publish only absent files and dedicated drop-in directories.

    Directory parameters exist for private filesystem tests, not as public
    root overrides. The host adapter below always uses canonical paths.
    """
    journal_root = protected_dir(journal_root)
    bases = {"unit": protected_dir(systemd), "tmpfiles": protected_dir(tmpfiles)}
    files = expected_files(release, dedicated=dedicated)
    path = journal_root / ".install-units.json"
    if path.exists() or path.is_symlink():
        raise RecoveryRequired("unit installation receipt already exists")
    for kind, name in files:
        dest = bases[kind] / name
        if dest.exists() or dest.is_symlink():
            raise FileExistsError("existing product unit or tmpfiles configuration")
        if dest.parent != bases[kind] and (dest.parent.exists() or dest.parent.is_symlink()):
            raise FileExistsError("existing product unit drop-in directory")
    receipt = {"schema_version": 1, "dedicated": dedicated, "files": [], "directories": []}
    atomic_json(path, receipt)
    for (kind, name), data in files.items():
        dest = bases[kind] / name
        if dest.parent != bases[kind] and not dest.parent.exists():
            rel = dest.parent.relative_to(bases[kind]).as_posix()
            row = {"kind": kind, "name": rel, "status": "CREATING"}
            receipt["directories"].append(row)
            atomic_json(path, receipt)
            dest.parent.mkdir(mode=0o755)
            sync_dir(dest.parent.parent)
            info = dest.parent.stat()
            row.update(device=info.st_dev, inode=info.st_ino, status="CREATED")
            atomic_json(path, receipt)
        protected_dir(dest.parent)
        row = {"kind": kind, "name": name, "sha256": hashlib.sha256(data).hexdigest(), "status": "PENDING"}
        receipt["files"].append(row)
        atomic_json(path, receipt)
        publish(dest, data, receipt, path, row)
    return True


def verify_published_files(release, journal_root, *, dedicated, systemd=SYSTEMD, tmpfiles=TMPFILES_DIR):
    """Read-only verification of the complete, receipt-owned unit inventory."""
    bases = {"unit": protected_dir(systemd), "tmpfiles": protected_dir(tmpfiles)}
    receipt = read_json(protected_dir(journal_root) / ".install-units.json")
    expected = expected_files(release, dedicated=dedicated)
    if receipt.get("schema_version") != 1 or receipt.get("dedicated") is not dedicated:
        raise RecoveryRequired("unit receipt identity mismatch")
    rows = receipt["files"]
    if [(r["kind"], r["name"]) for r in rows] != list(expected):
        raise RecoveryRequired("unit receipt inventory incomplete")
    paths = []
    for row in rows:
        key = row["kind"], row["name"]
        path = bases[key[0]] / key[1]
        protected_dir(path.parent)
        info, digest = checked_file(path)
        if (row.get("status") != "PUBLISHED"
                or (info.st_dev, info.st_ino) != (row.get("device"), row.get("inode"))
                or digest != row.get("sha256") or digest != hashlib.sha256(expected[key]).hexdigest()):
            raise RecoveryRequired("published unit evidence differs")
        paths.append(str(path))
    return paths


def remove_files(release, journal_root, *, dedicated, systemd=SYSTEMD, tmpfiles=TMPFILES_DIR):
    """Compensate exactly recorded inodes; preserve changed/operator files."""
    journal_root = protected_dir(journal_root)
    path = journal_root / ".install-units.json"
    if not path.exists() and not path.is_symlink():
        return True
    bases = {"unit": protected_dir(systemd), "tmpfiles": protected_dir(tmpfiles)}
    receipt = read_json(path)
    expected = expected_files(release, dedicated=dedicated)
    if receipt.get("schema_version") != 1 or receipt.get("dedicated") is not dedicated:
        raise RecoveryRequired("unit receipt identity mismatch")
    keys = [(row["kind"], row["name"]) for row in receipt["files"]]
    if keys != list(expected)[:len(keys)]:
        raise RecoveryRequired("unexpected unit receipt inventory")
    for row in reversed(receipt["files"]):
        key = row["kind"], row["name"]
        dest = bases[key[0]] / key[1]
        if not dest.exists() and not dest.is_symlink():
            continue
        protected_dir(dest.parent)
        info, digest = checked_file(dest)
        if (row.get("status") not in ("PUBLISHING", "PUBLISHED")
                or (info.st_dev, info.st_ino) != (row.get("device"), row.get("inode"))
                or digest != row.get("sha256")
                or digest != hashlib.sha256(expected[key]).hexdigest()):
            raise RecoveryRequired("managed unit changed or not owned by transaction")
        dest.unlink()
        sync_dir(dest.parent)
    allowed_dirs = {("unit", name + ".d") for name in (API, SCHEDULER, MIGRATE)} if dedicated else set()
    for row in reversed(receipt["directories"]):
        key = row["kind"], row["name"]
        if key not in allowed_dirs:
            raise RecoveryRequired("unexpected drop-in directory")
        dest = bases[key[0]] / key[1]
        if not dest.exists() and not dest.is_symlink():
            continue
        protected_dir(dest)
        info = dest.stat()
        if (row.get("status") != "CREATED"
                or (info.st_dev, info.st_ino) != (row.get("device"), row.get("inode"))):
            raise RecoveryRequired("drop-in directory ownership not confirmed")
        dest.rmdir()  # never remove unknown content
        sync_dir(dest.parent)
    return True


def command(*args, timeout=30):
    return subprocess.run(args, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                          "LC_ALL": "C.UTF-8", "SYSTEMD_PAGER": "cat"},
                          text=True, capture_output=True, timeout=timeout)


class NativeServices:
    """Canonical host adapter; caller must hold the install lifecycle lock."""

    def __init__(self, release, *, dedicated, run=command):
        self.release = Path(release)
        self.dedicated = dedicated
        self.run = run
        self.target = "releases/" + self.release.name
        if self.release != ROOT / self.target:
            raise ValueError("service adapter requires canonical final release path")

    def ctl(self, *args, timeout=30):
        result = self.run("/usr/bin/systemctl", *args, timeout=timeout)
        if result.returncode:
            raise RuntimeError("systemd lifecycle command failed")
        return result.stdout.strip()

    def state(self, unit):
        if unit not in UNITS:
            raise ValueError("unexpected unit")
        out = self.ctl("show", "--property=LoadState,ActiveState,SubState,Result,UnitFileState", unit)
        result = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        if not {"LoadState", "ActiveState", "SubState"} <= result.keys():
            raise RuntimeError("incomplete systemd state")
        return result

    def stage(self):
        if current_target(ROOT) is not None:
            raise RecoveryRequired("existing current release requires repair or upgrade")
        stage_files(self.release, ROOT, dedicated=self.dedicated)
        if not switch_current(ROOT, expected=None, target=self.target):
            raise RecoveryRequired("candidate current switch failed")
        if self.run("/usr/bin/systemd-tmpfiles", "--create",
                    str(TMPFILES_DIR / TMPFILES)).returncode:
            raise RuntimeError("runtime tmpfiles creation failed")
        self.ctl("daemon-reload")
        return all(self.state(name)["LoadState"] == "loaded" for name in UNITS)

    def migrate(self):
        from install_database import migrate_fresh
        return migrate_fresh(self.release, Path("/etc/datarelay-control/datarelay-control.env"),
                             run_migrate_unit=self.start_migrate_unit)["db_revision_is_head"] is True

    def start_migrate_unit(self):
        # The migrate unit must run once, only after staged units and current
        # are ready, and before any API/scheduler activation.
        if any(self.state(unit)["ActiveState"] != "inactive" for unit in (API, SCHEDULER, TARGET)):
            raise RecoveryRequired("runtime active before migration")
        self.ctl("start", MIGRATE, timeout=660)
        status = self.state(MIGRATE)
        return status["ActiveState"] == "inactive" and status.get("Result") == "success"

    def stop_migration(self):
        self.ctl("stop", MIGRATE, timeout=180)
        return self.state(MIGRATE)["ActiveState"] == "inactive"

    def activate(self):
        self.ctl("enable", TARGET)
        self.ctl("start", TARGET, timeout=180)
        return (self.state(TARGET).get("UnitFileState") == "enabled"
                and all(self.state(name)["ActiveState"] == "active"
                        for name in (TARGET, API, SCHEDULER)))

    def deactivate(self):
        # Stop product runtime and any in-flight migration explicitly, even
        # if systemd target start failed partway. Never stop PostgreSQL here.
        self.ctl("stop", TARGET, API, SCHEDULER, MIGRATE, timeout=180)
        self.ctl("disable", TARGET)
        return all(self.state(name)["ActiveState"] == "inactive" for name in UNITS)

    def unstage(self):
        # Stage can fail before the manager loads any units. Do not issue
        # service commands for unowned/unloaded units in this phase.
        for unit in UNITS:
            status = self.state(unit)
            if status["ActiveState"] not in ("inactive", "failed"):
                raise RecoveryRequired("unit not stopped; preserve dependencies")
        remove_files(self.release, ROOT, dedicated=self.dedicated)
        self.ctl("daemon-reload")
        current = current_target(ROOT)
        if current not in (None, self.target):
            raise RecoveryRequired("current changed")
        return switch_current(ROOT, expected=current, target=None)
