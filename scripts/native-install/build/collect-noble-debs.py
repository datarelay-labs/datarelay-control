#!/usr/bin/env python3
"""Collect an authenticated, pinned Noble amd64 APT closure, without installing.

Run on a clean Ubuntu 24.04 build container. APT state, lists and archives
are private, and the solver starts with an empty dpkg status database.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

PACKAGES = ("postgresql-16", "postgresql-client-16", "postgresql-common",
            "nginx", "python3.12-venv")
KEYRING = "/usr/share/keyrings/ubuntu-archive-keyring.gpg"


def snapshot_id(value):
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", value):
        raise ValueError("invalid Ubuntu snapshot timestamp")
    date = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    if date < datetime(2024, 4, 25, tzinfo=timezone.utc) or date > datetime.now(timezone.utc):
        raise ValueError("snapshot must be an existing Noble date")
    return value


def prepare(root, snapshot, *, local=None):
    """Local is only used for offline solver verification of authenticated downloads."""
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(root)):
        raise ValueError("APT workspace must have a simple absolute path")
    for name in ("etc/parts", "etc/sources", "etc/preferences", "etc/auth",
                 "etc/trusted", "lists/partial", "archives/partial", "state", "log"):
        (root / name).mkdir(parents=True)
    (root / "state/status").touch()
    (root / "state/extended_states").touch()
    if local is None:
        # Use the exact official snapshot URI, never a mutable archive fallback.
        uri = f"https://snapshot.ubuntu.com/ubuntu/{snapshot}/"
        source = "".join(
            f"deb [arch=amd64 signed-by={KEYRING}] {uri} {suite} main universe\n"
            for suite in ("noble", "noble-updates", "noble-security")
        )
    else:
        source = f"deb [trusted=yes] {local.as_uri()} ./\n"
    (root / "etc/sources.list").write_text(source)
    values = {
        "Dir::Etc::main": "/dev/null", "Dir::Etc::parts": root / "etc/parts",
        "Dir::Etc::sourcelist": root / "etc/sources.list",
        "Dir::Etc::sourceparts": root / "etc/sources",
        "Dir::Etc::preferences": "/dev/null",
        "Dir::Etc::preferencesparts": root / "etc/preferences",
        "Dir::Etc::netrc": "/dev/null", "Dir::Etc::netrcparts": root / "etc/auth",
        "Dir::Etc::trusted": "/dev/null", "Dir::Etc::trustedparts": root / "etc/trusted",
        "Dir::Log": root / "log",
        "Dir::State": root / "state", "Dir::State::status": root / "state/status",
        "Dir::State::extended_states": root / "state/extended_states",
        "Dir::State::lists": root / "lists", "Dir::Cache": root / "archives",
        "Dir::Cache::archives": root / "archives",
        "APT::Architecture": "amd64", "APT::Install-Recommends": "false",
        "APT::Install-Suggests": "false", "Acquire::Retries": "0",
        "Acquire::Languages": "none", "APT::Update::Error-Mode": "any",
        "APT::Get::AllowUnauthenticated": "false",
        "Acquire::AllowInsecureRepositories": "false",
        "Acquire::AllowDowngradeToInsecureRepositories": "false",
    }
    config = root / "apt.conf"
    config.write_text("".join(f'{k} "{v}";\n' for k, v in values.items())
                      + 'APT::Architectures { "amd64"; };\n')
    return {**os.environ, "APT_CONFIG": str(config), "LC_ALL": "C"}


def apt(env, *args, capture=False):
    return subprocess.run(["apt-get", *args], env=env, check=True, text=True,
                          capture_output=capture, timeout=1800)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory(debs, output):
    import posixpath
    import tarfile

    rows = []
    seen = set()
    doc_files = set()
    doc_links = {}
    for path in sorted(debs.glob("*.deb")):
        def field(name):
            return subprocess.check_output(["dpkg-deb", "-f", str(path), name],
                                           text=True).strip()
        name, version, arch = field("Package"), field("Version"), field("Architecture")
        source = field("Source").split(" ", 1)[0] or name
        if not name or not version or arch not in {"all", "amd64"} or name in seen:
            raise ValueError("invalid or duplicate package")
        seen.add(name)
        # Collect actual copyright file paths and links, without unpacking or
        # executing package maintainer scripts. Resolve only inside doc tree.
        with subprocess.Popen(["dpkg-deb", "--fsys-tarfile", str(path)],
                              stdout=subprocess.PIPE) as process:
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                for member in archive:
                    rel = member.name.removeprefix("./").rstrip("/")
                    if not rel.startswith("usr/share/doc/"):
                        continue
                    if member.isfile() and rel.endswith("/copyright"):
                        doc_files.add(rel)
                    elif member.issym():
                        target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), member.linkname))
                        if target.startswith("usr/share/doc/"):
                            doc_links[rel] = target
                    elif member.islnk() and rel.endswith("/copyright"):
                        target = posixpath.normpath(member.linkname.removeprefix("./"))
                        if target.startswith("usr/share/doc/"):
                            doc_links[rel] = target
            if process.wait(timeout=120):
                raise ValueError("cannot read deb archive")
        rows.append((name, version, sha256(path), source))
    if not set(PACKAGES) <= seen:
        raise ValueError("required package set missing")

    def copyright_path(name):
        current = f"usr/share/doc/{name}/copyright"
        visited = set()
        while current not in visited:
            visited.add(current)
            if current in doc_files:
                return "/" + current
            parent = posixpath.dirname(current)
            if current in doc_links:
                current = doc_links[current]
            elif parent in doc_links:
                current = doc_links[parent] + "/copyright"
            else:
                break
        raise ValueError("missing copyright metadata: " + name)

    output.write_text("".join("\t".join((*row, copyright_path(row[0]))) + "\n"
                              for row in sorted(rows)))
    return seen


def planned_versions(text):
    """Exact package versions selected by the empty-status APT simulation."""
    result = {}
    for line in text.splitlines():
        if line.startswith(("Remv ", "Purg ")):
            raise ValueError("unexpected package removal in offline plan")
        if not line.startswith("Inst "):
            continue
        match = re.fullmatch(r"Inst ([A-Za-z0-9+.-]+)(?::(?:amd64|all))? \(([^ ]+) .+\)(?: \[.*\])?", line)
        if match is None or match[1] in result:
            raise ValueError("invalid or duplicate offline install record")
        result[match[1]] = match[2]
    if not result:
        raise ValueError("empty offline plan")
    return result


def collect(snapshot, out):
    snapshot_id(snapshot)
    if out.exists() or not out.parent.is_dir():
        raise ValueError("new output directory required")
    # The only external operations are authenticated APT metadata/downloads.
    # No apt install, dpkg invocation that installs, host package state or service changes.
    with tempfile.TemporaryDirectory(prefix=".noble-collect-", dir=out.parent) as directory:
        root = Path(directory)
        env = prepare(root / "online", snapshot)
        apt(env, "update")
        apt(env, "-y", "--download-only", "--no-install-recommends", "install", *PACKAGES)
        result = root / "result"
        debs = result / "debs"
        sbom = result / "sbom"
        debs.mkdir(parents=True)
        sbom.mkdir()
        for path in sorted((root / "online/archives").glob("*.deb")):
            shutil.copyfile(path, debs / path.name)
        # apt-ftparchive emits paths relative to the package directory.
        with (debs / "Packages").open("wb") as stream:
            subprocess.run(["apt-ftparchive", "packages", "."], cwd=debs, stdout=stream,
                           check=True, timeout=120)
        (debs / "Packages.gz").write_bytes(gzip.compress((debs / "Packages").read_bytes(), mtime=0))
        inventory(debs, sbom / "debs.txt")
        selected = {line.split("\t")[0]: line.split("\t")[1]
                    for line in (sbom / "debs.txt").read_text().splitlines()}
        (sbom / "debs-snapshot.txt").write_text(snapshot + "\n")
        # Independently re-solve against only the exact local repository,
        # starting from an empty package status, never install.
        offline = prepare(root / "offline", snapshot, local=debs)
        apt(offline, "update")
        plan = apt(offline, "-s", "--no-install-recommends", "install", *PACKAGES, capture=True)
        if selected != planned_versions(plan.stdout):
            raise ValueError("offline solver does not select the exact downloaded closure")
        (sbom / "debs-offline-plan.txt").write_text(plan.stdout)
        if out.exists():
            raise ValueError("output directory appeared")
        result.rename(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    try:
        collect(args.snapshot, args.out.absolute())
    except (OSError, ValueError, subprocess.SubprocessError):
        parser.exit(2, "NOBLE_DEB_COLLECTION=FAIL (no packages installed)\n")
    print("NOBLE_DEB_COLLECTION=PASS (download and offline solver only)")


if __name__ == "__main__":
    main()
