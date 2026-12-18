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
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import sys

PACKAGES = ("postgresql-16", "postgresql-client-16", "postgresql-common",
            "nginx", "python3.12-venv")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from native_apt import prepare, apt


def snapshot_id(value):
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", value):
        raise ValueError("invalid Ubuntu snapshot timestamp")
    date = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    if date < datetime(2024, 4, 25, tzinfo=timezone.utc) or date > datetime.now(timezone.utc):
        raise ValueError("snapshot must be an existing Noble date")
    return value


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
        offline = prepare(root / "offline", local=debs)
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
