#!/usr/bin/env python3
"""Assemble an unsigned native payload from exact source and prepared artifacts.

Signing, publication, OS dependency collection/closure qualification, and
target installation are separate gates. Never read a live installation.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import importlib.util
import io
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SOURCE_PATHS = (
    "requirements", "packaging/native", "scripts/native-install",
    "connectors", "templates", "scripts/ops/backup-postgres.sh",
    "scripts/release/bootstrap_env_secrets.py",
    "scripts/release/verify-signed-offline-bundle.py",
    "vendor/onprem-security/SHA256SUMS", "LICENSE",
)
DEB_PACKAGES = {"postgresql-16", "postgresql-client-16", "postgresql-common",
                "nginx", "python3.12-venv"}


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ValueError("missing build component")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_checksum(path, receipt):
    if path.is_symlink() or receipt.is_symlink() or not path.is_file() or not receipt.is_file():
        raise ValueError("invalid artifact or checksum file")
    expected = f"{sha256(path)}  {path.name}"
    if receipt.read_text().strip() != expected:
        raise ValueError("artifact checksum mismatch: " + path.name)


def extract_regular(archive, out):
    seen = set()
    for member in archive.getmembers():
        name = Path(member.name)
        if name.is_absolute() or ".." in name.parts or not (member.isfile() or member.isdir()):
            raise ValueError("unsafe archive member")
        if name in seen:
            raise ValueError("duplicate archive member")
        seen.add(name)
    archive.extractall(out, filter="data")


def copy_tree(source, destination, *, ignore=None):
    if source.is_symlink() or not source.is_dir():
        raise ValueError("invalid component directory")
    for path in source.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("invalid component file")
    shutil.copytree(source, destination, ignore=ignore)


def checksums(root):
    target = root / "SHA256SUMS"
    rows = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("invalid payload file")
        if path.is_file() and path != target:
            rel = path.relative_to(root).as_posix()
            if any(c in rel for c in ("\n", "\r", "\\")):
                raise ValueError("invalid checksum filename")
            rows.append(f"{sha256(path)}  {rel}\n")
    target.write_text("".join(rows), encoding="utf-8")


def validate_debs(root, inventory):
    """Validate indexed package bytes; dependency closure is a separate CI gate."""
    index = root / "Packages"
    data = index.read_text(encoding="utf-8")
    compressed = root / "Packages.gz"
    if compressed.exists() and gzip.decompress(compressed.read_bytes()) != index.read_bytes():
        raise ValueError("deb indexes disagree")
    records = {}
    packages = set()
    for paragraph in data.strip().split("\n\n"):
        row = {}
        for line in paragraph.splitlines():
            if line.startswith((" ", "\t")):
                continue
            key, sep, value = line.partition(":")
            if not sep or key in row:
                raise ValueError("invalid deb index")
            row[key] = value.strip()
        name = row["Filename"]
        if name.startswith("./"):
            name = name[2:]
        if Path(name).name != name or not name.endswith(".deb") or name in records:
            raise ValueError("invalid deb filename")
        path = root / name
        if (path.is_symlink() or not path.is_file() or row["Architecture"] not in {"all", "amd64"}
                or path.stat().st_size != int(row["Size"]) or sha256(path) != row["SHA256"]):
            raise ValueError("deb index mismatch: " + name)
        records[name] = (row["Package"], row["Version"], row["SHA256"])
        packages.add(row["Package"])
    if set(records) != {p.name for p in root.glob("*.deb")} or not DEB_PACKAGES <= packages:
        raise ValueError("incomplete deb package set")
    # Inventory format is package, version, hash, source package, copyright
    # path, tab-separated. Do not fabricate license or source metadata.
    entries = set()
    for line in inventory.read_text(encoding="utf-8").splitlines():
        fields = line.split("\t")
        if len(fields) != 5 or any(not x.strip() for x in fields):
            raise ValueError("invalid deb inventory")
        if tuple(fields[:3]) in entries:
            raise ValueError("duplicate deb inventory entry")
        entries.add(tuple(fields[:3]))
    if entries != set(records.values()):
        raise ValueError("deb inventory does not cover index")
    # The collector's exact snapshot and offline-solver receipt are part of
    # the payload contract. This is a receipt cross-check, not a fresh install.
    collector = load_module("native_deb_collector", HERE / "collect-noble-debs.py")
    collector.snapshot_id((inventory.parent / "debs-snapshot.txt").read_text().strip())
    expected = {package: version for package, version, _ in records.values()}
    if len(expected) != len(records) or expected != collector.planned_versions(
            (inventory.parent / "debs-offline-plan.txt").read_text()):
        raise ValueError("offline deb closure receipt does not match index")


def write_archive(payload, target):
    with target.open("xb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
                for path in sorted(payload.rglob("*")):
                    member = archive.gettarinfo(str(path), arcname=path.relative_to(payload).as_posix())
                    if not (member.isfile() or member.isdir()):
                        raise ValueError("invalid payload member")
                    member.uid = member.gid = member.mtime = 0
                    member.uname = member.gname = ""
                    member.mode = 0o755 if member.isdir() or member.mode & 0o111 else 0o644
                    member.pax_headers = {}
                    if member.isfile():
                        with path.open("rb") as stream:
                            archive.addfile(member, stream)
                    else:
                        archive.addfile(member)


def assemble(repo, commit, version, frontend, wheel_dirs, first_party, dataplane_receipt,
             debs, sbom, out, *, with_mcp=False, test_only=False):
    if not re.fullmatch(r"(0|[1-9][0-9]{0,7})\.(0|[1-9][0-9]{0,7})\.(0|[1-9][0-9]{0,7})", version):
        raise ValueError("invalid bundle version")
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "--verify",
                                   "--end-of-options", commit + "^{commit}"], text=True).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("invalid commit identity")
    if frontend.name != f"datarelay-control-frontend-{sha}.tar.gz":
        raise ValueError("frontend artifact belongs to a different commit")
    verify_checksum(frontend, Path(str(frontend) + ".sha256"))
    if out.exists():
        raise FileExistsError("output directory already exists")
    if not out.parent.is_dir():
        raise ValueError("output parent must exist")
    identity = load_module("native_build_identity", HERE / "stage-build-identity.py")
    runtime = load_module("native_runtime_profile", HERE / "stage-runtime-profile.py")
    inventory = load_module("native_verify_sbom", HERE / "verify-sbom.py")
    if test_only and (not inventory.hosted_fixture_context(sha) or version not in ("0.0.1","0.0.2") or with_mcp):
        raise ValueError("test-only bundle is restricted to the hosted fixture lane and versions")
    # Private temporary workspace; only a completed unsigned artifact is
    # moved into the new output directory. Failed builds cannot be installed.
    with tempfile.TemporaryDirectory(prefix=".native-build-", dir=out.parent) as directory:
        work = Path(directory)
        source, payload = work / "source", work / "payload"
        source.mkdir()
        payload.mkdir()
        paths = SOURCE_PATHS + (("requirements-mcp.txt",) if with_mcp else ())
        contents = subprocess.check_output(["git", "-C", str(repo), "archive", "--format=tar",
                                            sha, "--", *paths])
        with tarfile.open(fileobj=io.BytesIO(contents), mode="r:") as archive:
            extract_regular(archive, source)
        security_wheels = list(first_party.glob("datarelay_onprem_security-*.whl"))
        dataplane_wheels = list(first_party.glob("datarelay_dataplane-*.whl"))
        if len(security_wheels) != 1 or len(dataplane_wheels) != 1:
            raise ValueError("expected one wheel for each first-party distribution")
        verify_checksum(security_wheels[0], source / "vendor/onprem-security/SHA256SUMS")
        verify_checksum(dataplane_wheels[0], dataplane_receipt)
        staged = work / "runtime"
        runtime.stage(source, wheel_dirs, first_party, staged, with_mcp=with_mcp)
        shutil.move(staged / "wheelhouse", payload / "wheelhouse")
        shutil.move(staged / "runtime.lock.txt", payload / "runtime.lock.txt")
        release = payload / "release"
        identity.stage(repo, sha, release)
        copy_tree(source / "scripts/native-install", release / "native-install")
        copy_tree(source / "packaging/native", release / "packaging/native",
                  ignore=shutil.ignore_patterns("mcp"))
        if with_mcp:
            copy_tree(staged / "release/packaging/native/mcp", release / "packaging/native/mcp")
        copy_tree(source / "scripts/release", release / "scripts/release")
        for name in ("connectors", "templates", "scripts/ops"):
            copy_tree(source / name, release / name)
        shutil.copyfile(source / "LICENSE", release / "LICENSE")
        dist = payload / "frontend-dist"
        dist.mkdir()
        with tarfile.open(frontend, "r:gz") as archive:
            extract_regular(archive, dist)
        if not (dist / "index.html").is_file() or not (dist / "assets").is_dir():
            raise ValueError("incomplete frontend artifact")
        if with_mcp and not (dist / "mcp-consent.html").is_file():
            raise ValueError("MCP consent frontend artifact missing")
        copy_tree(dist, release / "frontend/dist")
        copy_tree(release / "native-install", payload / "scripts/native-install")
        copy_tree(release / "packaging/native", payload / "scripts/packaging/native")
        copy_tree(debs, payload / "debs")
        copy_tree(sbom, payload / "sbom")
        if not (payload / "sbom/THIRD_PARTY_RUST_CRATES.json").is_file():
            raise ValueError("Rust inventory missing")
        verdict = inventory.validate(payload / "runtime.lock.txt", payload / "sbom",test_only=test_only)
        if not (verdict["private_fixture_admitted"] if test_only else verdict["component_inventory_qualified"]):
            raise ValueError("component inventory is not qualified")
        validate_debs(payload / "debs", payload / "sbom/debs.txt")
        (payload / "VERSION").write_text(version + "\n")
        shutil.copyfile(payload / "VERSION", release / "VERSION")
        shutil.copyfile(release / "app/BUILD_IDENTITY.json", payload / "BUILD_IDENTITY.json")
        checksums(release)
        checksums(payload)
        name = f"datarelay-control-native-{version}-noble-amd64.tar.gz"
        artifact = work / name
        write_archive(payload, artifact)
        out.mkdir(exist_ok=False)
        shutil.move(artifact, out / name)
        (out / (name + ".sha256")).write_text(f"{sha256(out / name)}  {name}\n")
    return out / name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--version", required=True)
    parser.add_argument("--frontend-archive", type=Path, required=True)
    parser.add_argument("--wheel-dir", type=Path, action="append", required=True)
    parser.add_argument("--first-party-dir", type=Path, required=True)
    parser.add_argument("--dataplane-checksum", type=Path, required=True)
    parser.add_argument("--debs-dir", type=Path, required=True)
    parser.add_argument("--sbom-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--with-mcp", action="store_true")
    parser.add_argument("--test-only", action="store_true")
    args = parser.parse_args()
    try:
        artifact = assemble(ROOT, args.commit, args.version, args.frontend_archive, args.wheel_dir,
                            args.first_party_dir, args.dataplane_checksum, args.debs_dir,
                            args.sbom_dir, args.out, with_mcp=args.with_mcp,test_only=args.test_only)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError, tarfile.TarError) as exc:
        parser.exit(2, f"Native bundle assembly refused: {exc}\n")
    print("NATIVE_UNSIGNED_ARTIFACT=" + str(artifact))


if __name__ == "__main__":
    main()
