#!/usr/bin/env python3
"""Native environment bootstrap and protection salt lifecycle.

Planning is pure. The explicit file writer backs up an existing configuration
before replacing it atomically; no service or database operations are performed.
The caller must establish fresh vs. existing install from lifecycle state,
not infer it from whether a salt key happens to be present.
"""
from collections.abc import Mapping
import secrets
import argparse
import os
import re
import stat
import tempfile
from pathlib import Path

import sys

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
from app.production_security import secret_is_insecure

SALT_KEY = "GDC_PROTECTION_HASH_SALT"
LEGACY_KEY = "GDC_PROTECTION_HASH_SALT_LEGACY_ACCEPTED"
LEGACY_SALT = "change-me-protection-salt"


def plan_protection_salt(values: Mapping[str, str], *, existing_install: bool) -> dict[str, str]:
    """Return only the assignments required; never rotate a present salt.

    Existing configurations without an explicit salt used the historical
    placeholder. Explicitly retain that value and record compatibility.
    Fresh configurations must not use the legacy exception.
    """
    if existing_install:
        if SALT_KEY in values:
            return {}
        return {SALT_KEY: LEGACY_SALT, LEGACY_KEY: "true"}

    if SALT_KEY not in values:
        salt = secrets.token_urlsafe(48)
    else:
        salt = values[SALT_KEY]
        # Do not silently repair or rotate an explicitly supplied weak value.
        if secret_is_insecure(salt) or salt.strip().casefold() == LEGACY_SALT:
            raise ValueError(f"{SALT_KEY} must be a unique strong value for a fresh install")
    changes = {}
    if SALT_KEY not in values:
        changes[SALT_KEY] = salt
    if values.get(LEGACY_KEY, "false").strip().lower() != "false":
        changes[LEGACY_KEY] = "false"
    return changes

# Native configuration is a single-line KEY=value file consumed by systemd.
# Never source it as shell code. Preserve unrelated assignments byte-for-byte.
_ASSIGNMENT = re.compile(r"^[ \t]*([A-Za-z_][A-Za-z0-9_]*)[ \t]*=(.*)$")
UNIT_OWNED_KEYS = frozenset({
    "GDC_ENABLE_IN_PROCESS_SCHEDULER", "GDC_DB_POOL_SIZE", "GDC_DB_MAX_OVERFLOW",
    "MALLOC_ARENA_MAX", "PYTHONDONTWRITEBYTECODE",
})
_SECRET_LENGTHS = {"SECRET_KEY": 48, "JWT_SECRET_KEY": 48,
                   "ENCRYPTION_KEY": 32, "GDC_PROXY_RELOAD_TOKEN": 32}


def parse_native_env(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _ASSIGNMENT.fullmatch(line)
        if not match:
            raise ValueError("unsupported native env syntax")
        key, value = match.groups()
        if key in values:
            raise ValueError(f"duplicate env assignment: {key}")
        value = value.strip()
        if "\x00" in value:
            raise ValueError(f"invalid env assignment: {key}")
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0] or value[0] in value[1:-1] or "\\" in value[1:-1]:
                raise ValueError(f"unsupported quoted assignment: {key}")
            value = value[1:-1]
        elif any(ch in value for ch in ("'", '"', "\\", "\x00")):
            raise ValueError(f"unsupported env assignment: {key}")
        values[key] = value
    forbidden = sorted(UNIT_OWNED_KEYS.intersection(values))
    if forbidden:
        raise ValueError("unit-owned env assignments: " + ", ".join(forbidden))
    return values


def plan_native_env(values: Mapping[str, str], *, existing_install: bool) -> dict[str, str]:
    changes = plan_protection_salt(values, existing_install=existing_install)
    if existing_install:
        # Missing unrelated secrets are not regenerated during upgrades.
        return changes
    for key, size in _SECRET_LENGTHS.items():
        if key not in values:
            changes[key] = secrets.token_urlsafe(size)
        elif secret_is_insecure(values[key]):
            raise ValueError(f"{key} must be a unique strong value for a fresh install")
    return changes


def render_assignments(original: str, changes: Mapping[str, str]) -> str:
    if not changes:
        return original
    # The planner only generates portable unquoted assignments.
    for key, value in changes.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            raise ValueError(f"unsupported generated value: {key}")
    remaining = dict(changes)
    lines = []
    for line in original.splitlines(keepends=True):
        m = _ASSIGNMENT.fullmatch(line.rstrip("\r\n"))
        if m and m.group(1) in remaining:
            key = m.group(1)
            ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            lines.append(f"{key}={remaining.pop(key)}{ending}")
        else:
            lines.append(line)
    text = "".join(lines)
    if remaining:
        if text and not text.endswith("\n"):
            text += "\n"
        text += "".join(f"{k}={v}\n" for k, v in remaining.items())
    return text


def _write_private_file(directory: Path, prefix: str, data: bytes, mode: int = 0o600,
                        owner: tuple[int, int] | None = None) -> Path:
    fd, name = tempfile.mkstemp(prefix=prefix, dir=directory)
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            if owner and (os.fstat(handle.fileno()).st_uid, os.fstat(handle.fileno()).st_gid) != owner:
                os.fchown(handle.fileno(), *owner)
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        return path
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def bootstrap_native_env(path: Path, *, existing_install: bool, backup_dir: Path | None = None) -> bool:
    # Caller serializes lifecycle operations. Refuse symlinks, unprotected files
    # and stale source identity; never print actual configuration values.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        mode = stat.S_IMODE(info.st_mode)
        if not stat.S_ISREG(info.st_mode) or mode not in (0o600, 0o640) or info.st_nlink != 1:
            raise ValueError("native env must be a private regular file (0600 or 0640)")
        original = handle.read()
    try:
        text = original.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("native env must be UTF-8") from None
    changes = plan_native_env(parse_native_env(text), existing_install=existing_install)
    if not changes:
        return False
    updated = render_assignments(text, changes).encode("utf-8")
    if existing_install:
        if backup_dir is None:
            raise ValueError("existing install requires a private backup directory")
        backup_info = backup_dir.lstat()
        if not stat.S_ISDIR(backup_info.st_mode) or stat.S_IMODE(backup_info.st_mode) & 0o077:
            raise ValueError("backup directory must be private")
        _write_private_file(backup_dir, path.name + ".", original)
        _fsync_dir(backup_dir)
    replacement = _write_private_file(path.parent, "." + path.name + ".", updated, mode, (info.st_uid, info.st_gid))
    try:
        current = path.lstat()
        if (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_size) != (
            info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size
        ):
            raise ValueError("environment changed during bootstrap")
        os.replace(replacement, path)
        _fsync_dir(path.parent)
    finally:
        replacement.unlink(missing_ok=True)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Bootstrap a native environment file")
    parser.add_argument("--env", required=True, type=Path)
    parser.add_argument("--mode", required=True, choices=("fresh", "existing"))
    parser.add_argument("--backup-dir", type=Path)
    args = parser.parse_args()
    try:
        changed = bootstrap_native_env(args.env, existing_install=args.mode == "existing", backup_dir=args.backup_dir)
    except (OSError, ValueError) as exc:
        # Error text is controlled; OS errors can include paths but never values.
        parser.exit(2, f"Native bootstrap failed: {exc}\n")
    print("NATIVE_ENV_UPDATED" if changed else "NATIVE_ENV_UNCHANGED")


if __name__ == "__main__":
    main()
