"""Offline package application for the native installer.

The operator-confirmed host lifecycle owns this phase and its lock. Only
the exact revalidated local Debian package set is eligible. APT planning
remains read-only; host package application is a distinct operation.
Shared package upgrades cannot be silently undone. A failed transaction
with changed package state requires explicit operator reconciliation.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

from install_transaction import atomic_json, protected_dir, read_json, sync_dir, RecoveryRequired
from native_apt import prepare, apt

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("install_apt_plan", HERE / "apt-plan.py")
planner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(planner)
DPKG_STATUS = Path("/var/lib/dpkg/status")
EXTENDED_STATES = Path("/var/lib/apt/extended_states")
POLICY = Path("/usr/sbin/policy-rc.d")
NO_MAIN = Path("/etc/postgresql-common/createcluster.d/00-datarelay-control-no-main.conf")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def package_state():
    """Capture both dpkg inventory and APT automatic/manual mark evidence.

    A missing extended_states file is distinct from an empty file. This
    snapshot detects drift but does not replace APT's own locking.
    """
    try:
        marks = digest(EXTENDED_STATES)
    except FileNotFoundError:
        marks = None
    return {"status_sha256": digest(DPKG_STATUS), "extended_states_sha256": marks}


def command(args, *, env, timeout=1800):
    return subprocess.run(args, env=env, capture_output=True, text=True, timeout=timeout)


def clean_env(config):
    return {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C",
            "APT_CONFIG": str(config), "DEBIAN_FRONTEND": "noninteractive"}


def selected_debs(repository, actions):
    """Resolve exact signed index records, then verify actual package metadata."""
    repository = protected_dir(repository)
    records = {}
    for paragraph in (repository / "Packages").read_text(encoding="utf-8").strip().split("\n\n"):
        row = {}
        for line in paragraph.splitlines():
            if line.startswith((" ", "\t")):
                continue
            key, sep, value = line.partition(":")
            if not sep or key in row:
                raise ValueError("malformed package index")
            row[key] = value.strip()
        key = row["Package"], row["Version"]
        name = row["Filename"].removeprefix("./")
        if (key in records or not re.fullmatch(r"[A-Za-z0-9+_.:%~-]+\.deb", name)
                or row["Architecture"] not in ("amd64", "all")):
            raise ValueError("ambiguous or invalid local package")
        records[key] = row, repository / name
    files = []
    names = set()
    for action in actions:
        package = action["package"]
        base, sep, architecture = package.partition(":")
        if (not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", base)
                or (sep and architecture != "amd64") or base in names):
            raise ValueError("invalid package action")
        names.add(base)
        row, path = records[(base, action["candidate"])]
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_size != int(row["Size"]) or digest(path) != row["SHA256"]):
            raise ValueError("local package bytes changed")
        result = command(["/usr/bin/dpkg-deb", "--show",
                          "--showformat=${Package}\t${Version}\t${Architecture}", str(path)],
                         env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, timeout=10)
        if (result.returncode or result.stdout.strip().split("\t") !=
                [base, action["candidate"], row["Architecture"]]):
            raise ValueError("local package metadata mismatch")
        files.append(path)
    return files


def same_actions(left, right):
    key = lambda row: (row["package"], row["previous"] or "", row["candidate"])
    return sorted(map(key, left)) == sorted(map(key, right))


def apt_args(files, *, simulate):
    # No package names or arbitrary arguments from a caller: only verified
    # absolute paths returned by selected_debs.
    if not files:
        raise ValueError("empty package invocation")
    return ["/usr/bin/apt-get", "-s" if simulate else "-y",
            "--no-download", "--no-remove", "--no-install-recommends",
            "-o", "Dpkg::Options::=--force-confold", "install",
            *[str(path) for path in files]]


def plan_local_files(repository, workspace, approved_actions, *, installed_status=DPKG_STATUS):
    """Read-only actual APT solve of exactly the files intended for installation."""
    files = selected_debs(repository, approved_actions)
    if not files:
        return []
    root = workspace / "apt-local-files"
    env = prepare(root, local=repository, installed_status=installed_status)
    env = clean_env(env["APT_CONFIG"])
    apt(env, "update", capture=True)
    result = command(apt_args(files, simulate=True), env=env)
    if result.returncode or not same_actions(planner.check_plan(result.stdout), approved_actions):
        raise ValueError("local file APT plan differs from admitted package plan")
    return files


def guard_file(path, body, mode, receipt, state_path):
    """Never replace an existing package-service policy or cluster guard."""
    protected_dir(path.parent)
    if path.exists() or path.is_symlink():
        raise RecoveryRequired("existing package guard requires operator reconciliation")
    fd, name = tempfile.mkstemp(prefix=".datarelay-package-", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
            info = os.fstat(stream.fileno())
        row = {"path": str(path), "mode": mode, "device": info.st_dev, "inode": info.st_ino,
               "sha256": hashlib.sha256(body).hexdigest()}
        receipt["guards"].append(row)
        atomic_json(state_path, receipt)
        os.link(temp, path, follow_symlinks=False)
        temp.unlink()
        sync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def guard_directories(receipt, state_path):
    # PostgreSQL-common may not yet be installed. Provision only the two
    # fixed parent directories of the temporary createcluster guard.
    for path in (NO_MAIN.parent.parent, NO_MAIN.parent):
        protected_dir(path.parent)
        if path.exists() or path.is_symlink():
            protected_dir(path)
            continue
        row = {"path": str(path), "status": "CREATING"}
        receipt["directories"].append(row)
        atomic_json(state_path, receipt)
        path.mkdir(mode=0o755)
        sync_dir(path.parent)
        info = path.stat()
        row.update(device=info.st_dev, inode=info.st_ino, status="CREATED")
        atomic_json(state_path, receipt)


def restore_guards(receipt):
    allowed = {str(POLICY), str(NO_MAIN)}
    for row in reversed(receipt["guards"]):
        if row["path"] not in allowed:
            raise RecoveryRequired("unexpected package guard path")
        path = Path(row["path"])
        if not path.exists() and not path.is_symlink():
            continue
        protected_dir(path.parent)
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != row["mode"]
                or (info.st_dev, info.st_ino) != (row["device"], row["inode"])
                or digest(path) != row["sha256"]):
            raise RecoveryRequired("package guard identity changed; preserve it")
        path.unlink()
        sync_dir(path.parent)
    # Once APT may have run, its package-owned directory effects cannot
    # be treated as temporary. Only pre-effect guard directories qualify.
    if not receipt.get("effect_started", False):
        for row in reversed(receipt.get("directories", [])):
            path = Path(row["path"])
            if path not in (NO_MAIN.parent, NO_MAIN.parent.parent):
                raise RecoveryRequired("unexpected package guard directory")
            if not path.exists() and not path.is_symlink():
                continue
            protected_dir(path)
            info = path.stat()
            if (row.get("status") != "CREATED" or (info.st_dev, info.st_ino) !=
                    (row.get("device"), row.get("inode"))):
                raise RecoveryRequired("guard directory ownership not confirmed")
            path.rmdir()
            sync_dir(path.parent)


def apply_packages(payload, workspace, journal_root, approved_actions):
    """Actual local-only APT effect. Must be called by confirmed host installer.

    No call from dry-run or qualification on a shared development host.
    Revalidate host package state immediately before applying. If the
    host package state changes, a later failed install is recovery-required,
    rather than automatically removing or downgrading shared packages.
    """
    if os.geteuid() != 0:
        raise ValueError("package installation requires root")
    journal_root = protected_dir(journal_root)
    state_path = journal_root / ".install-packages.json"
    if state_path.exists() or state_path.is_symlink():
        raise RecoveryRequired("package receipt already exists")
    before = package_state()
    current = planner.plan(payload / "debs", workspace)["install_actions"]
    if not same_actions(current, approved_actions):
        raise RecoveryRequired("host package plan changed")
    files = plan_local_files(payload / "debs", workspace, approved_actions)
    if package_state() != before:
        raise RecoveryRequired("host package state changed")
    receipt = {"schema_version": 2, "before_package_state": before,
               "actions": approved_actions, "guards": [], "directories": [],
               "effect_started": False, "status": "PREPARING"}
    atomic_json(state_path, receipt)
    if not files:
        if package_state() != before:
            raise RecoveryRequired("host package state changed before no-op")
        receipt["status"] = "APPLIED"
        receipt["after_package_state"] = before
        atomic_json(state_path, receipt)
        return True
    if POLICY.exists() or POLICY.is_symlink():
        raise RecoveryRequired("existing policy-rc.d must be preserved")
    postgres_new = any(row["package"].split(":")[0] == "postgresql-16"
                       and row["previous"] is None for row in approved_actions)
    try:
        guard_file(POLICY, b"#!/bin/sh\nexit 101\n", 0o755, receipt, state_path)
        if postgres_new:
            guard_directories(receipt, state_path)
            guard = payload / "release/packaging/native/postgres/createcluster-no-main.conf"
            guard_file(NO_MAIN, guard.read_bytes(), 0o644, receipt, state_path)
        if package_state() != before:
            raise RecoveryRequired("host package state changed before apply")
        receipt["status"] = "APPLYING"
        receipt["effect_started"] = True
        atomic_json(state_path, receipt)
        config = workspace / "apt-local-files/apt.conf"
        env = clean_env(config)
        args = apt_args(files, simulate=False)
        # Use the live dpkg state only in the explicitly effectful phase.
        # No network sources or implicit download are permitted.
        args[1:1] = ["-o", "Dir::State::status=" + str(DPKG_STATUS),
                     "-o", "Dir::State::extended_states=" + str(EXTENDED_STATES)]
        result = command(args, env=env)
        if result.returncode:
            raise RuntimeError("offline APT installation failed")
        after = planner.plan(payload / "debs", workspace)["install_actions"]
        if after:
            raise RuntimeError("installed package closure not satisfied")
        receipt["status"] = "APPLIED"
        receipt["after_package_state"] = package_state()
        atomic_json(state_path, receipt)
    finally:
        restore_guards(receipt)
    return True


def compensate_packages(journal_root):
    """Restore temporary guards; do not undo unknown/shared package effects."""
    path = protected_dir(journal_root) / ".install-packages.json"
    if not path.exists() and not path.is_symlink():
        return True
    receipt = read_json(path)
    if receipt.get("schema_version") not in (1, 2):
        raise RecoveryRequired("unknown package receipt")
    restore_guards(receipt)
    # Legacy receipts never captured package marks, so cannot prove exact
    # restoration even when dpkg status happens to match.
    return (receipt["schema_version"] == 2
            and receipt.get("effect_started") is False
            and package_state() == receipt.get("before_package_state"))
