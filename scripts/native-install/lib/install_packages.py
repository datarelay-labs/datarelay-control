"""Offline package application for the native installer.

The operator-confirmed host lifecycle owns this phase and its lock. Only
the exact revalidated local Debian package set is eligible. APT planning
remains read-only; host package application is a distinct operation.
Shared package upgrades cannot be silently undone. A failed transaction
with changed package state requires explicit operator reconciliation.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import fcntl
import importlib.util
import os
from pathlib import Path
import re
import shutil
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


def stage_cached_debs(files, actions, cache):
    """Populate only a new private APT cache, using APT's archive names."""
    cache = protected_dir(cache)
    records = {}
    for action, source in zip(actions, files, strict=True):
        package = action["package"].split(":")[0]
        version = action["candidate"]
        result = command(["/usr/bin/dpkg-deb", "--show",
                          "--showformat=${Package}\t${Version}\t${Architecture}", str(source)],
                         env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, timeout=10)
        fields = result.stdout.strip().split("\t")
        if (result.returncode or len(fields) != 3 or fields[:2] != [package, version]
                or fields[2] not in ("amd64", "all")
                or not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", package)
                or not re.fullmatch(r"[0-9][A-Za-z0-9.+:~\-]*", version)
                or package in records):
            raise ValueError("invalid cache package identity")
        target = cache / f"{package}_{version.replace(':', '%3a')}_{fields[2]}.deb"
        expected = digest(source)
        with source.open("rb") as original, target.open("xb") as staged:
            shutil.copyfileobj(original, staged)
            staged.flush()
            os.fsync(staged.fileno())
        if digest(target) != expected:
            raise RecoveryRequired("cached package bytes differ")
        records[package] = {"path": str(target), "sha256": expected, "architecture": fields[2]}
    sync_dir(cache)
    return records


def stage_package_marks(directory, expected):
    """Private copy for APT's mutable selection bookkeeping.

    Existing host auto/manual decisions are never rewritten by the
    installer. Newly installed packages receive no new host auto mark,
    consistent with the lifecycle rule that OS packages may be shared.
    Pre-existing mark records, including stale records, remain untouched.
    """
    directory = protected_dir(directory)
    try:
        body = EXTENDED_STATES.read_bytes()
        observed = hashlib.sha256(body).hexdigest()
    except FileNotFoundError:
        body, observed = b"", None
    if observed != expected:
        raise RecoveryRequired("APT marks changed before staging")
    path = directory / "effect-extended_states"
    with path.open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(body)
        stream.flush()
        os.fsync(stream.fileno())
    sync_dir(directory)
    return {"path": str(path), "sha256": hashlib.sha256(body).hexdigest()}


def validate_staged_marks(receipt):
    marks = receipt["working_marks"]
    path = Path(marks["path"])
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600
            or digest(path) != marks["sha256"]):
        raise RecoveryRequired("private APT marks changed before admission")


def verify_host_marks(receipt):
    if package_state()["extended_states_sha256"] != receipt["before_package_state"]["extended_states_sha256"]:
        raise RecoveryRequired("host APT marks changed; preserve operator state")


def validate_apt_protocol(protocol, actions, archives):
    """APT hook v3 describes the actual unpack/configure operations."""
    header, separator, rows = protocol.partition("\n\n")
    if not separator or header.splitlines()[0:1] != ["VERSION 3"]:
        raise RecoveryRequired("unexpected APT action protocol")
    approved = {row["package"].split(":")[0]: row for row in actions}
    if len(approved) != len(actions) or set(archives) != set(approved):
        raise RecoveryRequired("ambiguous approved package plan")
    unpacked, configured = set(), set()
    for line in rows.splitlines():
        fields = line.split()
        if len(fields) != 9 or fields[0] not in approved:
            raise RecoveryRequired("unadmitted APT operation")
        package, previous, old_arch, old_multi, direction, candidate, new_arch, new_multi, operation = fields
        row = approved[package]
        old = row["previous"] or "-"
        new = row["candidate"]
        multi_types = {"same", "foreign", "allowed", "none", "no"}
        if ((previous, direction, candidate) != (old, "=" if old == new else "<", new)
                or old_arch not in ({"-"} if old == "-" else {"amd64", "all"})
                or old_multi not in (multi_types | {"-"} if old == "-" else multi_types)
                or new_arch != archives[package]["architecture"]
                or new_multi not in multi_types):
            raise RecoveryRequired("APT package version or architecture plan changed")
        if operation == "**CONFIGURE**":
            if package in configured:
                raise RecoveryRequired("duplicate APT configuration")
            configured.add(package)
            continue
        archive = archives[package]
        path = Path(archive["path"])
        if (operation != str(path) or package in unpacked
                or not stat.S_ISREG(path.lstat().st_mode)
                or path.lstat().st_nlink != 1 or digest(path) != archive["sha256"]):
            raise RecoveryRequired("APT archive or operation differs from approved plan")
        unpacked.add(package)
    if unpacked != set(approved):
        raise RecoveryRequired("APT unpack plan incomplete")


def require_frontend_lock(path):
    # APT's frontend POSIX lock must remain held during the action hook.
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RecoveryRequired("invalid APT frontend lock")
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        raise RecoveryRequired("APT frontend lock not held")
    finally:
        os.close(fd)


def apply_guard_hook(state_path, payload, protocol):
    """Called by APT before dpkg, while the frontend lock is held."""
    require_frontend_lock(DPKG_STATUS.parent / "lock-frontend")
    receipt = read_json(state_path)
    if (receipt.get("schema_version") != 2 or receipt.get("status") != "APPLYING"
            or receipt.get("lock_verified") or package_state() != receipt["before_package_state"]):
        raise RecoveryRequired("APT locked admission state differs")
    validate_staged_marks(receipt)
    validate_apt_protocol(protocol, receipt["actions"], receipt["archives"])
    guard_file(POLICY, b"#!/bin/sh\nexit 101\n", 0o755, receipt, state_path)
    if any(row["package"].split(":")[0] == "postgresql-16" and row["previous"] is None
           for row in receipt["actions"]):
        guard_directories(receipt, state_path)
        guard = payload / "release/packaging/native/postgres/createcluster-no-main.conf"
        guard_file(NO_MAIN, guard.read_bytes(), 0o644, receipt, state_path)
    receipt["lock_verified"] = True
    atomic_json(state_path, receipt)


def restore_guard_hook(state_path):
    """Normal and dpkg-error cleanup inside APT's frontend lock."""
    require_frontend_lock(DPKG_STATUS.parent / "lock-frontend")
    receipt = read_json(state_path)
    if receipt.get("schema_version") != 2 or receipt.get("status") != "APPLYING":
        raise RecoveryRequired("invalid APT cleanup receipt")
    restore_guards(receipt)
    receipt["guards_restored"] = True
    atomic_json(state_path, receipt)
    verify_host_marks(receipt)
    receipt["host_marks_verified"] = True
    atomic_json(state_path, receipt)


@contextmanager
def package_cleanup_lock():
    """Fallback cleanup only if neither APT nor dpkg is still active."""
    with ExitStack() as stack:
        for name in ("lock-frontend", "lock"):
            fd = os.open(DPKG_STATUS.parent / name,
                         os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
            stack.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise RecoveryRequired("invalid package cleanup lock")
            try:
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RecoveryRequired("package manager still active; retain guard evidence") from None
        yield


def reconcile_guards(receipt):
    # Do not touch shared guard files while a package manager may be using
    # them. An interrupted APT process may leave an active dpkg child.
    if receipt.get("effect_started") and any(
            Path(row["path"]).exists() or Path(row["path"]).is_symlink()
            for row in receipt["guards"]):
        with package_cleanup_lock():
            restore_guards(receipt)
    else:
        restore_guards(receipt)


def apt_hook_args(workspace, state_path, payload):
    """Generate private fixed executables, not caller-supplied shell hooks."""
    workspace = protected_dir(workspace)
    prefix = ("#!/usr/bin/python3 -I\n"
              "import sys\nfrom pathlib import Path\n"
              f"sys.path.insert(0, {str(HERE)!r})\n")
    def publish(name, body):
        path = workspace / name
        if not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(path)):
            raise ValueError("APT hook path must be a simple absolute path")
        with path.open("x") as stream:
            os.fchmod(stream.fileno(), 0o700)
            stream.write(prefix + body)
            stream.flush()
            os.fsync(stream.fileno())
        sync_dir(workspace)
        return path
    admission = publish("apt-effect-admission",
            "from install_packages import apply_guard_hook\n"
            "try:\n"
            "    data = sys.stdin.read(1048577)\n"
            "    if len(data) > 1048576: raise ValueError('oversized APT protocol')\n"
            f"    apply_guard_hook(Path({str(state_path)!r}), Path({str(payload)!r}), data)\n"
            "except Exception:\n"
            "    sys.stderr.write('NATIVE_APT_LOCKED_ADMISSION=FAIL\\n')\n"
            "    sys.exit(1)\n")
    cleanup = publish("apt-effect-cleanup",
            "from install_packages import restore_guard_hook\n"
            "try:\n"
            f"    restore_guard_hook(Path({str(state_path)!r}))\n"
            "except Exception:\n"
            "    sys.stderr.write('NATIVE_APT_LOCKED_CLEANUP=FAIL\\n')\n"
            "    sys.exit(1)\n")
    return ["-o", "DPkg::Lock::Timeout=0",
            "-o", "DPkg::Pre-Install-Pkgs::=" + str(admission),
            "-o", "DPkg::Tools::options::" + str(admission) + "::Version=3",
            "-o", "DPkg::Post-Invoke::=" + str(cleanup)]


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


def apply_packages(payload, workspace, journal_root, approved_actions, *, mode="dedicated"):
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
    planner.validate_mode_actions(approved_actions, mode)
    before = package_state()
    current = planner.plan(payload / "debs", workspace, mode=mode)["install_actions"]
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
    # --no-download cannot use an empty archive cache, even for local file
    # sources. Stage the exact validated files before entering live APT.
    receipt["archives"] = stage_cached_debs(files, approved_actions,
                                            workspace / "apt-local-files/archives")
    receipt["working_marks"] = stage_package_marks(
        workspace / "apt-local-files/state", before["extended_states_sha256"])
    hook = apt_hook_args(workspace, state_path, payload)
    if package_state() != before:
        raise RecoveryRequired("host package state changed before apply")
    receipt["status"] = "APPLYING"
    receipt["effect_started"] = True
    atomic_json(state_path, receipt)
    try:
        config = workspace / "apt-local-files/apt.conf"
        env = clean_env(config)
        args = apt_args(files, simulate=False)
        # APT acquires its own live dpkg frontend lock; its action hook
        # revalidates both state fingerprints and exact archive operations
        # before creating temporary guards and allowing dpkg to run.
        args[1:1] = ["-o", "Dir::State::status=" + str(DPKG_STATUS),
                     "-o", "Dir::State::extended_states=" + receipt["working_marks"]["path"], *hook]
        result = command(args, env=env)
        receipt = read_json(state_path)
        if (result.returncode or receipt.get("lock_verified") is not True
                or receipt.get("guards_restored") is not True
                or receipt.get("host_marks_verified") is not True):
            raise RuntimeError("offline APT installation, locked admission or cleanup failed")
        after = planner.plan(payload / "debs", workspace, mode=mode)["install_actions"]
        if after:
            raise RuntimeError("installed package closure not satisfied")
        after_state = package_state()
        if after_state["extended_states_sha256"] != before["extended_states_sha256"]:
            raise RecoveryRequired("host APT marks changed after package application")
        receipt["status"] = "APPLIED"
        receipt["after_package_state"] = after_state
        atomic_json(state_path, receipt)
    finally:
        # The hook records its own durable guard ownership; never clean
        # from the parent's stale in-memory copy.
        reconcile_guards(read_json(state_path))
    return True


def compensate_packages(journal_root):
    """Restore temporary guards; do not undo unknown/shared package effects."""
    path = protected_dir(journal_root) / ".install-packages.json"
    if not path.exists() and not path.is_symlink():
        return True
    receipt = read_json(path)
    if receipt.get("schema_version") not in (1, 2):
        raise RecoveryRequired("unknown package receipt")
    reconcile_guards(receipt)
    # Legacy receipts never captured package marks, so cannot prove exact
    # restoration even when dpkg status happens to match.
    return (receipt["schema_version"] == 2
            and receipt.get("effect_started") is False
            and package_state() == receipt.get("before_package_state"))
