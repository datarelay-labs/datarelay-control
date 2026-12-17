#!/usr/bin/env python3
"""Pre-venv PF-12C verification and private staging; never execute bundle code."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile

FIELDS = {"schema_version", "product_ref", "release_ref", "version", "kind",
          "artifact_filename", "artifact_sha256", "artifact_bytes", "publisher_key_ref"}
HEX = re.compile(r"[0-9a-f]{64}")
REF = re.compile(r"[a-z][a-z0-9_.-]{0,95}")
VERSION = re.compile(r"(0|[1-9][0-9]{0,7})\.(0|[1-9][0-9]{0,7})\.(0|[1-9][0-9]{0,7})")
# SubjectPublicKeyInfo: Ed25519 OID 1.3.101.112, absent parameters, 32-byte key.
ED25519_DER_PREFIX = bytes.fromhex("302a300506032b6570032100")
MAX_PAYLOAD = 20 * 1024**3
MAX_MEMBERS = 200_000


def reject_links(path):
    if any(p.is_symlink() for p in (path.absolute(), *path.absolute().parents)):
        raise ValueError("symlinked input")


def open_regular(path):
    reject_links(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("non-regular input")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def limited(path, limit):
    with open_regular(path) as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError("invalid verification file size")
    return data


def unique(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("duplicate JSON field")
        data[key] = value
    return data


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def path_name(value):
    path = PurePosixPath(value)
    if (not value or path.is_absolute() or ".." in path.parts or path.as_posix() != value
            or value == "." or any(ord(c) < 32 or ord(c) == 127 or c == "\\" for c in value)):
        raise ValueError("invalid payload path")
    return path


def parse_manifest(data, archive_name, publisher):
    doc = json.loads(data, object_pairs_hook=unique)
    if not isinstance(doc, dict) or set(doc) != FIELDS:
        raise ValueError("invalid manifest fields")
    if type(doc["schema_version"]) is not int or doc["schema_version"] != 1:
        raise ValueError("invalid manifest schema")
    if doc["product_ref"] != "datarelay.control" or doc["kind"] != "product_release":
        raise ValueError("incorrect product or artifact kind")
    if doc["publisher_key_ref"] != publisher or not matches(REF, publisher):
        raise ValueError("incorrect publisher")
    if not matches(REF, doc["release_ref"]) or not matches(VERSION, doc["version"]):
        raise ValueError("invalid release identity")
    if (doc["artifact_filename"] != archive_name or
            archive_name != f"datarelay-control-native-{doc['version']}-noble-amd64.tar.gz"):
        raise ValueError("incorrect native archive name")
    if not matches(HEX, doc["artifact_sha256"]) or type(doc["artifact_bytes"]) is not int:
        raise ValueError("invalid archive digest or size")
    if not 0 < doc["artifact_bytes"] <= MAX_PAYLOAD:
        raise ValueError("archive exceeds native staging limit")
    return doc


def run_openssl(*args):
    result = subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=15)
    return result.stdout


def hash_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot_archive(source, destination, doc):
    digest = hashlib.sha256()
    total = 0
    with open_regular(source) as stream, destination.open("xb") as target:
        while chunk := stream.read(1024 * 1024):
            total += len(chunk)
            if total > doc["artifact_bytes"]:
                raise ValueError("archive length mismatch")
            digest.update(chunk)
            target.write(chunk)
    if total != doc["artifact_bytes"] or not hmac.compare_digest(digest.hexdigest(), doc["artifact_sha256"]):
        raise ValueError("archive hash mismatch")


def extract_archive(archive, destination):
    seen = set()
    total = 0
    with tarfile.open(archive, "r:gz") as source:
        for member in source:
            path = path_name(member.name)
            if (path in seen or len(seen) >= MAX_MEMBERS or member.mode & 0o7000
                    or not (member.isfile() or member.isdir()) or member.issparse()):
                raise ValueError("unsafe or duplicate archive member")
            seen.add(path)
            target = destination / path
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total += member.size
            if total > MAX_PAYLOAD:
                raise ValueError("unpacked payload exceeds staging limit")
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.extractfile(member) as stream, target.open("xb") as output:
                shutil.copyfileobj(stream, output, length=1024 * 1024)
            if target.stat().st_size != member.size:
                raise ValueError("truncated archive member")
            # Preserve executable intent only; no archive ownership or special bits.
            target.chmod(0o700 if member.mode & 0o111 else 0o600)


def verify_inventory(root):
    listing = root / "SHA256SUMS"
    rows = {}
    for line in listing.read_text(encoding="utf-8").splitlines():
        digest, sep, name = line.partition("  ")
        if not sep or not matches(HEX, digest):
            raise ValueError("invalid checksum record")
        path = path_name(name)
        if path in rows or path == PurePosixPath("SHA256SUMS"):
            raise ValueError("duplicate or recursive checksum")
        rows[path] = digest
    actual = {PurePosixPath(p.relative_to(root).as_posix()) for p in root.rglob("*")
              if p.is_file() and p != listing}
    if not rows or actual != rows.keys():
        raise ValueError("checksum inventory coverage mismatch")
    for path, digest in rows.items():
        if not hmac.compare_digest(hash_file(root / path), digest):
            raise ValueError("payload hash mismatch")


MCP_ARTIFACTS = {"schema-v1.sql", "datarelay-control-api.service.d/50-native-mcp.conf"}
RUNTIME_PROFILE_FIELDS = ("runtime_profile", "runtime_profile_lock_sha256")
RUNTIME_PIN = re.compile(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.+!-]+)(?: --hash=sha256:[0-9a-f]{64})+")


def profile_evidence(document):
    return {key: document[key] for key in RUNTIME_PROFILE_FIELDS if key in document}


def require_profile_binding(observed, verified):
    if profile_evidence(observed) != profile_evidence(verified):
        raise ValueError("verified runtime profile differs")


def runtime_profile(payload):
    """Classify the authenticated runtime payload, never select host activation.

    A consent HTML file alone is not an MCP profile (the base frontend can
    contain it). The exact lock and both copies of optional artifacts must
    agree. No bundle Python code is imported by the pre-venv verifier.
    """
    lock = limited(payload / "runtime.lock.txt", 4 * 1024**2)
    pins = {}
    for line in lock.decode("utf-8").splitlines():
        match = RUNTIME_PIN.fullmatch(line)
        if match is None:
            raise ValueError("invalid runtime profile lock")
        name = re.sub(r"[-_.]+", "-", match[1]).lower()
        if name in pins:
            raise ValueError("duplicate runtime profile pin")
        pins[name] = match[2]
    release = payload / "release/packaging/native/mcp"
    installer = payload / "scripts/packaging/native/mcp"
    optional = "mcp" in pins
    if not optional:
        if any(p.exists() or p.is_symlink() for p in (release, installer)):
            raise ValueError("MCP artifacts without runtime profile")
        return {}
    for root in (release, installer):
        reject_links(root)
        if not root.is_dir():
            raise ValueError("incomplete MCP runtime profile")
        files = set()
        for entry in root.rglob("*"):
            reject_links(entry)
            if entry.is_file():
                files.add(entry.relative_to(root).as_posix())
            elif not entry.is_dir():
                raise ValueError("invalid MCP runtime artifact")
        if files != MCP_ARTIFACTS:
            raise ValueError("incomplete or unexpected MCP runtime artifacts")
    def profile_hash(path):
        with open_regular(path) as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    for name in MCP_ARTIFACTS:
        if profile_hash(release / name) != profile_hash(installer / name):
            raise ValueError("MCP installer and release artifacts differ")
    consent = payload / "frontend-dist/mcp-consent.html"
    if profile_hash(consent) != profile_hash(payload / "release/frontend/dist/mcp-consent.html"):
        raise ValueError("MCP consent artifact differs")
    report = json.loads(limited(payload / "sbom/component-inventory-validation.json", 65536),
                        object_pairs_hook=unique)
    if (report.get("test_only") is not False
            or report.get("component_inventory_qualified") is not True
            or report.get("python_lock_coverage") is not True):
        raise ValueError("MCP profile requires strict component inventory")
    return {"runtime_profile": "mcp",
            "runtime_profile_lock_sha256": hashlib.sha256(lock).hexdigest()}


def verify_inventory_scope(payload,doc):
    report=payload/"sbom/component-inventory-validation.json"
    if not report.exists():
        return  # older signed layout; existing compatibility preserved
    evidence=json.loads(limited(report,65536),object_pairs_hook=unique)
    if evidence.get("test_only") is True:
        if (doc["publisher_key_ref"]!="datarelay.fixture" or
                not doc["release_ref"].startswith("control.fixture.noble.") or
                doc["version"] not in ("0.0.1","0.0.2") or
                evidence.get("private_fixture_admitted") is not True or
                evidence.get("release_eligible") is not False or
                evidence.get("python_lock_coverage") is not True):
            raise ValueError("test-only inventory cannot be admitted as a release")
    elif evidence.get("component_inventory_qualified") is not True:
        raise ValueError("component inventory not qualified")


def verify(archive, manifest, signature, key, pin, publisher, out):
    for path in (archive, manifest, signature, key, out):
        reject_links(path)
    if archive.parent.resolve() != manifest.parent.resolve() or signature.parent.resolve() != manifest.parent.resolve():
        raise ValueError("package inputs must share directory")
    if key.resolve().is_relative_to(manifest.parent.resolve()):
        raise ValueError("trust anchor must be outside package")
    if not matches(HEX, pin) or out.exists() or not out.parent.is_dir():
        raise ValueError("invalid trust pin or staging destination")
    if out.resolve().is_relative_to(manifest.parent.resolve()):
        raise ValueError("staging destination must be outside package")
    parent = out.parent.stat()
    if parent.st_uid != os.geteuid() or stat.S_IMODE(parent.st_mode) & 0o022:
        raise ValueError("staging parent must be owned by verifier and not writable by others")
    signed = limited(manifest, 16384)
    sig = limited(signature, 64)
    pem = limited(key, 8192)
    if len(sig) != 64:
        raise ValueError("invalid Ed25519 signature length")
    with tempfile.TemporaryDirectory(prefix=".native-verify-", dir=out.parent) as directory:
        work = Path(directory)
        # The exact verified bytes, not a second read of mutable input paths,
        # are used by OpenSSL, the manifest parser and the archive extractor.
        for name, data in (("manifest", signed), ("signature", sig), ("key", pem)):
            (work / name).write_bytes(data)
        der = run_openssl("pkey", "-pubin", "-in", str(work / "key"), "-outform", "DER")
        if (len(der) != len(ED25519_DER_PREFIX) + 32 or not der.startswith(ED25519_DER_PREFIX)
                or not hmac.compare_digest(hashlib.sha256(der).hexdigest(), pin)):
            raise ValueError("publisher trust mismatch")
        run_openssl("pkeyutl", "-verify", "-pubin", "-inkey", str(work / "key"),
                    "-rawin", "-in", str(work / "manifest"), "-sigfile", str(work / "signature"))
        doc = parse_manifest(signed, archive.name, publisher)
        snapshot = work / "archive.tar.gz"
        snapshot_archive(archive, snapshot, doc)
        payload = work / "payload"
        payload.mkdir(mode=0o700)
        extract_archive(snapshot, payload)
        for name in ("release", "wheelhouse", "debs", "frontend-dist", "scripts", "sbom"):
            if not (payload / name).is_dir():
                raise ValueError("incomplete native layout")
        for name in ("runtime.lock.txt", "BUILD_IDENTITY.json", "VERSION", "SHA256SUMS"):
            if not (payload / name).is_file():
                raise ValueError("incomplete native layout")
        verify_inventory(payload)
        verify_inventory(payload / "release")
        verify_inventory_scope(payload,doc)
        profile = runtime_profile(payload)
        if (payload / "VERSION").read_text().strip() != doc["version"] or (
                payload / "release/VERSION").read_bytes() != (payload / "VERSION").read_bytes():
            raise ValueError("payload version mismatch")
        if (payload / "release/app/BUILD_IDENTITY.json").read_bytes() != (
                payload / "BUILD_IDENTITY.json").read_bytes():
            raise ValueError("build identity mismatch")
        if out.exists():
            raise ValueError("staging destination appeared during verification")
        # Caller owns a private staging parent. No system path is selected by
        # the archive; a successful extraction is not installation authority.
        payload.rename(out)
    return {**doc, "manifest_sha256": hashlib.sha256(signed).hexdigest(), **profile}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "manifest", "signature", "trusted-public-key", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--expected-public-key-sha256", required=True)
    parser.add_argument("--expected-publisher", required=True)
    args = parser.parse_args()
    try:
        verify(args.archive, args.manifest, args.signature, args.trusted_public_key,
               args.expected_public_key_sha256, args.expected_publisher, args.out)
    except (OSError, ValueError, TypeError, tarfile.TarError, subprocess.SubprocessError):
        parser.exit(4, "NATIVE_BUNDLE_VERIFICATION=FAIL (no installation)\n")
    print("NATIVE_BUNDLE_VERIFICATION=PASS (private staging only; installation not authorized)")


if __name__ == "__main__":
    main()
