#!/usr/bin/env python3
"""Read-only host package admission against an already verified local repository.

This diagnostic does not establish signature trust or authorize installation.
The actual installer must verify the bundle and recheck host state before effects.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import tempfile

from native_apt import prepare, apt

PACKAGES = ("postgresql-16", "postgresql-client-16", "postgresql-common",
            "nginx", "python3.12-venv")
EXTERNAL_PACKAGES = ("postgresql-client-16", "nginx", "python3.12-venv")


def validate_mode_actions(actions, mode):
    if mode not in ("dedicated", "external"):
        raise ValueError("invalid database mode")
    if mode == "external" and any(
            re.fullmatch(r"postgresql(?:-[0-9]+(?:-.*)?|-common)?", row["package"].split(":")[0])
            for row in actions):
        raise ValueError("external mode cannot install or upgrade local PostgreSQL server packages")
    return actions


def check_plan(text):
    installs = []
    configurations = {}
    for line in text.splitlines():
        if line.startswith(("Remv ", "Purg ")):
            raise ValueError("APT would remove an installed package")
        if line.startswith("Conf "):
            match = re.fullmatch(
                r"Conf ([A-Za-z0-9+.-]+(?::[A-Za-z0-9-]+)?) \(([^ ]+) .+\)(?: \[.*\])?", line)
            if match is None:
                raise ValueError("unexpected APT configure record")
            package, candidate = match.groups()
            if package in configurations:
                raise ValueError("duplicate package configuration")
            configurations[package] = candidate
            continue
        if not line.startswith("Inst "):
            continue
        match = re.fullmatch(
            r"Inst ([A-Za-z0-9+.-]+(?::[A-Za-z0-9-]+)?)(?: \[([^ ]+)\])? \(([^ ]+) .+\)(?: \[.*\])?",
            line)
        if match is None:
            raise ValueError("unexpected APT install record")
        package, previous, candidate = match.groups()
        if previous:
            result = subprocess.run(["dpkg", "--compare-versions", candidate, "lt", previous],
                                    capture_output=True, timeout=5)
            if result.returncode == 0:
                raise ValueError("APT would downgrade an installed package: " + package)
            if result.returncode != 1:
                raise ValueError("invalid Debian package version comparison")
        installs.append({"package": package, "previous": previous, "candidate": candidate})
    if len({row["package"] for row in installs}) != len(installs):
        raise ValueError("duplicate package action")
    admitted = {row["package"]: row["candidate"] for row in installs}
    if any(admitted.get(package) != candidate for package, candidate in configurations.items()):
        raise ValueError("APT would configure a package outside the admitted installation")
    return installs


def plan(repository, workspace, *, installed_status=Path("/var/lib/dpkg/status"), mode="dedicated"):
    validate_mode_actions([], mode)
    required = PACKAGES if mode == "dedicated" else EXTERNAL_PACKAGES
    if repository.is_symlink() or not repository.is_dir() or not installed_status.is_file():
        raise ValueError("local package repository or installed state missing")
    with tempfile.TemporaryDirectory(prefix="native-apt-plan-", dir=workspace) as directory:
        root = Path(directory)
        env = prepare(root / "apt", local=repository.absolute(), installed_status=installed_status)
        apt(env, "update", capture=True)
        result = apt(env, "-s", "--no-install-recommends", "install", *required, capture=True)
        actions = validate_mode_actions(check_plan(result.stdout), mode)
        return {"ok": True, "install_actions": actions, "package_count": len(actions),
                "installation_authorized": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verified-payload", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--database-mode", choices=("dedicated", "external"), default="dedicated")
    args = parser.parse_args()
    try:
        if not (args.verified_payload / "SHA256SUMS").is_file():
            raise ValueError("verified payload layout required")
        result = plan(args.verified_payload / "debs", args.workspace.absolute(), mode=args.database_mode)
    except (OSError, ValueError, subprocess.SubprocessError):
        parser.exit(3, "NATIVE_APT_PREFLIGHT=FAIL (no host package changes)\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
