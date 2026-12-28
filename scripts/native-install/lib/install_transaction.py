"""Durable ordered native-install transaction and compensation contract.

The protected operator-owned journal lives alongside the releases, not in
a service-writable directory. A step must record intent before its first
effect. Compensation callbacks inspect their exact owned resource and
return only after restoring and checking it. An ambiguous effect is never
reported as rolled back. This module does not itself authorize host effects.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from enum import Enum

# Order follows native-linux-install.md 10.3. Admission and cryptographic
# verification happen before creating a transaction.
PHASES = ("packages", "directories", "release", "configuration", "database",
          "units", "migration", "activation", "nginx", "health", "install-state")
VERSION = re.compile(r"(0|[1-9][0-9]{0,7})\.(0|[1-9][0-9]{0,7})\.(0|[1-9][0-9]{0,7})")
DIGEST = re.compile(r"[0-9a-f]{64}")


class RecoveryRequired(RuntimeError):
    """A transaction cannot safely continue without explicit reconciliation."""


# Qualification-only failure observation. The default is inert. Never
# retain exception text, command output, paths, arguments or frame locals.
_FAILURE_OBSERVER = ContextVar("native_failure_observer", default=None)
_DIAGNOSTIC_SOURCES = frozenset({
    "operator-cli.py", "install-plan.py", "apt-plan.py", "native_apt.py",
    "install_host.py", "install_transaction.py", "install_packages.py",
    "install_database.py", "install_service.py", "install_nginx.py",
    "install_backup.py", "install_upgrade.py", "install_purge.py",
    "install_reinstall.py", "prepare-release.py", "verify-bundle.py",
})
_DIAGNOSTIC_DIR = Path(__file__).resolve().parent


@contextmanager
def observe_failures(observer):
    """Internal scoped observer, not an admission or effect switch."""
    token = _FAILURE_OBSERVER.set(observer)
    try:
        yield
    finally:
        _FAILURE_OBSERVER.reset(token)


def report_failure(stage, exc):
    observer = _FAILURE_OBSERVER.get()
    if observer is None:
        return
    try:
        if stage not in ("bundle-verification", "lifecycle-admission",
                "purge.cluster", "purge.directory", "purge.user", "purge.group", "purge.nginx-default", *(
                kind+"."+phase for kind in ("apply", "compensate") for phase in PHASES), *(
                kind+"."+phase for kind in ("upgrade", "upgrade-compensation", "rollback")
                for phase in ("STAGING", "STAGED", "QUIESCING", "BACKING_UP", "BACKED_UP",
                              "CONFIGURING", "CONFIGURED", "UPDATING_UNITS", "UNITS_UPDATED",
                              "SWITCHING", "SWITCHED", "MIGRATING", "MIGRATED", "RESTORING",
                              "RESTORED", "ACTIVATING", "VERIFYING", "COMMITTING", "COMPLETE",
                              "ROLLING_BACK"))):
            return
        kind = next((cls.__name__ for cls in (RecoveryRequired, ValueError, KeyError,
                    TypeError, OSError, subprocess.SubprocessError, RuntimeError)
                     if isinstance(exc, cls)), "Exception")
        sites = []
        tb = exc.__traceback__
        while tb is not None:
            code = tb.tb_frame.f_code
            path = Path(code.co_filename)
            if (path.parent.resolve() == _DIAGNOSTIC_DIR and path.name in _DIAGNOSTIC_SOURCES
                    and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", code.co_name)):
                sites.append({"file":path.name,"function":code.co_name,"line":tb.tb_lineno})
            tb = tb.tb_next
        observer({"stage":stage,"error_type":kind,"sites":sites[-8:]})
    except Exception:
        # Diagnostics must never replace the original failure or prevent
        # the journal/compensation from completing.
        pass


class Compensation(Enum):
    # Only a resource-specific callback that has independently established
    # safety may return RETAINED. It is not restoration and never exit 5.
    RETAINED = "RETAINED"


@dataclass(frozen=True)
class Step:
    name: str
    apply: object
    compensate: object


def protected_dir(path):
    path = Path(path).absolute()
    if any(item.is_symlink() for item in (path, *path.parents)):
        raise ValueError("transaction directory must not contain symlinks")
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o022:
        raise ValueError("transaction directory must be operator-owned and protected")
    return path


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def rename_noreplace(source, target):
    """Linux-native atomic publication without overwriting an existing path."""
    import ctypes
    # Ubuntu Noble provides renameat2. Fail closed if the filesystem or
    # kernel does not support RENAME_NOREPLACE; never fall back to replace.
    libc = ctypes.CDLL(None,use_errno=True)
    rename = libc.renameat2
    rename.argtypes = (ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(-100,os.fsencode(source),-100,os.fsencode(target),1)!=0:
        error=ctypes.get_errno()
        raise OSError(error,os.strerror(error),str(target))


def atomic_json(path, value, *, replace=True):
    fd, name = tempfile.mkstemp(prefix=".install-journal-", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temp, path)
        else:
            rename_noreplace(temp,path)
        sync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def read_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise RecoveryRequired("untrusted transaction journal")
        data = stream.read(65537)
    if len(data) > 65536:
        raise RecoveryRequired("transaction journal too large")
    return json.loads(data)


@contextmanager
def exclusive(root):
    root = protected_dir(root)
    lock = root / ".install.lock"
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise RecoveryRequired("untrusted lifecycle lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RecoveryRequired("another lifecycle operation is active") from None
        yield root
    finally:
        os.close(fd)


def validate_steps(steps):
    if tuple(step.name for step in steps) != PHASES:
        raise ValueError("installer must supply the complete ordered phase contract")
    if any(not callable(step.apply) or not callable(step.compensate) for step in steps):
        raise ValueError("installer must supply effect and compensation handlers")


def validate_identity(version, digest, mode, plan_digest):
    if not isinstance(version, str) or VERSION.fullmatch(version) is None:
        raise ValueError("invalid release version")
    if not isinstance(digest, str) or DIGEST.fullmatch(digest) is None:
        raise ValueError("invalid artifact digest")
    if not isinstance(plan_digest, str) or DIGEST.fullmatch(plan_digest) is None:
        raise ValueError("invalid immutable install plan digest")
    if mode not in ("dedicated", "external"):
        raise ValueError("invalid database mode")


def compensate(path, state, steps):
    """Compensate only phases with durable intent, in reverse order."""
    by_name = {step.name: step for step in steps}
    state["status"] = "ROLLING_BACK"
    atomic_json(path, state)
    # An interrupted or failed apply may have partially changed its target.
    # Do not treat a missing completion record as absence of effects.
    retained = False
    for row in reversed(state["phases"]):
        if row["status"] == "RESTORED":
            continue
        name = row["name"]
        row["status"] = "COMPENSATING"
        atomic_json(path, state)
        try:
            outcome = by_name[name].compensate()
            if outcome is Compensation.RETAINED:
                # Retained is an explicit, verified non-restoration. The
                # callback guarantees earlier compensation is safe without
                # deleting its dependencies. Unknown effects still stop.
                if name not in ("migration", "database", "configuration", "release",
                                "directories", "packages", "install-state"):
                    raise RecoveryRequired("retention not valid for active runtime phase")
                retained = True
            elif outcome is not True:
                raise RecoveryRequired("compensation not independently confirmed")
        except Exception as exc:
            report_failure("compensate."+name, exc)
            row["status"] = "RECOVERY_REQUIRED"
            state["status"] = "RECOVERY_REQUIRED"
            atomic_json(path, state)
            # Stop rather than remove dependencies of a resource that may
            # still be running. Preserve the remaining rollback evidence.
            return 6
        row["status"] = "RETAINED" if outcome is Compensation.RETAINED else "RESTORED"
        atomic_json(path, state)
    state["status"] = "RECOVERY_REQUIRED" if retained else "ROLLED_BACK"
    atomic_json(path, state)
    return 6 if retained else 5


def execute(root, *, version, digest, mode, plan_digest, steps):
    """Run ordered fresh-install phases, with durable intent and compensation.

    Exit 0 means all supplied phases confirmed, 5 means all begun effects
    confirmed restored, 6 means recovery needed. Only a real host backend
    with postcondition checks can supply host-installation evidence.
    """
    validate_steps(steps)
    validate_identity(version, digest, mode, plan_digest)
    with exclusive(root) as root:
        journal = root / ".install-transaction.json"
        if journal.exists() or journal.is_symlink():
            # Never implicitly rerun a completed or interrupted installation.
            raise RecoveryRequired("existing transaction; reconcile before another operation")
        state = {"schema_version": 1, "operation": "install", "version": version,
                 "artifact_sha256": digest, "plan_sha256": plan_digest, "mode": mode, "status": "INSTALLING",
                 "phases": []}
        atomic_json(journal, state)
        for step in steps:
            row = {"name": step.name, "status": "APPLYING"}
            state["phases"].append(row)
            atomic_json(journal, state)
            try:
                if step.apply() is not True:
                    raise RuntimeError("effect not independently confirmed")
            except Exception as exc:
                report_failure("apply."+step.name, exc)
                return compensate(journal, state, steps)
            row["status"] = "APPLIED"
            atomic_json(journal, state)
        state["status"] = "COMMITTED"
        atomic_json(journal, state)
        return 0


def recover(root, *, version, digest, mode, plan_digest, steps, admit=None):
    """Explicit reconciliation only; never automatically resume unknown effects."""
    validate_steps(steps)
    validate_identity(version, digest, mode, plan_digest)
    with exclusive(root) as root:
        journal = root / ".install-transaction.json"
        state = read_json(journal)
        if (state.get("schema_version") != 1 or state.get("operation") != "install"
                or state.get("version") != version or state.get("artifact_sha256") != digest
                or state.get("mode") != mode or state.get("plan_sha256") != plan_digest
                or state.get("status") not in ("INSTALLING", "ROLLING_BACK", "RECOVERY_REQUIRED")):
            raise RecoveryRequired("journal identity or recovery state mismatch")
        rows = state.get("phases")
        if (not isinstance(rows, list) or len(rows) > len(PHASES)
                or any(not isinstance(row, dict) for row in rows)):
            raise RecoveryRequired("invalid transaction phases")
        if tuple(row.get("name") for row in rows) != PHASES[:len(rows)]:
            raise RecoveryRequired("invalid transaction phase order")
        if any(row.get("status") not in ("APPLYING", "APPLIED", "COMPENSATING",
                                        "RECOVERY_REQUIRED", "RESTORED", "RETAINED") for row in rows):
            raise RecoveryRequired("invalid transaction phase status")
        # Concrete backends bind their separate resource receipt under the
        # same lock before any compensation, not at a racy pre-lock check.
        if admit is not None and admit() is not True:
            raise RecoveryRequired("resource recovery admission not confirmed")
        # Explicit recovery requires the same verified artifact and
        # resource-specific, idempotent compensation handlers.
        return compensate(journal, state, steps)


def current_target(root):
    current = root / "current"
    if not current.is_symlink():
        if current.exists():
            raise RecoveryRequired("current is not a product release symlink")
        return None
    value = os.readlink(current)
    if not value.startswith("releases/") or VERSION.fullmatch(value.removeprefix("releases/")) is None:
        raise RecoveryRequired("current points outside the release layout")
    candidate = root / value
    if candidate.is_symlink() or not candidate.is_dir() or (root / "releases").is_symlink():
        raise RecoveryRequired("current target is not a regular release directory")
    return value


def switch_current(root, *, expected, target):
    """Atomic current update, refusing any unexpected existing pointer.

    Must run under the lifecycle lock. The target is a relative versioned
    release path; None removes only the exact expected product symlink.
    """
    root = protected_dir(root)
    if current_target(root) != expected:
        raise RecoveryRequired("current pointer changed")
    if target is None:
        if expected is not None:
            (root / "current").unlink()
            sync_dir(root)
        return current_target(root) is None
    if not isinstance(target, str) or not target.startswith("releases/") or VERSION.fullmatch(target.removeprefix("releases/")) is None:
        raise ValueError("invalid release target")
    candidate = root / target
    if candidate.is_symlink() or not candidate.is_dir() or (root / "releases").is_symlink():
        raise ValueError("release target missing")
    if expected is None:
        # Atomic no-replace creation: even a non-cooperating operator who
        # creates current after the check must not be overwritten.
        try:
            (root / "current").symlink_to(target)
        except FileExistsError:
            raise RecoveryRequired("current appeared during creation") from None
        sync_dir(root)
        return current_target(root) == target
    # Private temporary directory avoids a predictable replacement link.
    with tempfile.TemporaryDirectory(prefix=".current-", dir=root) as directory:
        temp = Path(directory) / "current"
        temp.symlink_to(target)
        os.replace(temp, root / "current")
        sync_dir(root)
    return current_target(root) == target
