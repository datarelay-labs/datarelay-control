#!/usr/bin/env python3
"""Prepare a verified, inactive release at its final private staging path.

The caller must separately qualify host admission, authorization, durable
installation state and activation. No current symlink, host package,
database, user, service, or configuration is changed here.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("native_verify_bundle", HERE / "verify-bundle.py")
verifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verifier)
PIN = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9_.-]*)==([a-zA-Z0-9][a-zA-Z0-9_.+!-]*)(?: --hash=sha256:[0-9a-f]{64})+")
BOOTSTRAP = {"pip", "setuptools", "wheel"}


def normalized(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def lock_versions(path):
    result = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = PIN.fullmatch(line)
        if match is None:
            raise ValueError("runtime lock must contain only exact named, hashed wheel pins")
        name = normalized(match[1])
        if name in result or name in BOOTSTRAP:
            raise ValueError("unexpected duplicate or bootstrap package")
        result[name] = match[2]
    if not result:
        raise ValueError("empty runtime lock")
    return result


def private_parent(path):
    verifier.reject_links(path)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o022:
        raise ValueError("caller must own a protected preparation parent")


def run(args, *, cwd, capture=False, timeout=180):
    # No inherited PYTHONPATH, PIP_* overrides, or configured package index.
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8",
           "HOME": str(cwd), "PIP_CONFIG_FILE": os.devnull,
           "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(args, cwd=cwd, env=env, check=True, capture_output=True,
                          text=True, timeout=timeout).stdout


def install_runtime(release, payload):
    pins = lock_versions(payload / "runtime.lock.txt")
    if (release / "venv").exists():
        raise ValueError("release contains unexpected venv")
    wheelhouse = payload / "wheelhouse"
    if not list(wheelhouse.glob("*.whl")) or any(not p.is_file() or p.is_symlink()
                                               or p.suffix != ".whl" for p in wheelhouse.iterdir()):
        raise ValueError("invalid wheelhouse")
    run(["/usr/bin/python3.12", "-I", "-m", "venv", str(release / "venv")], cwd=release)
    python = str(release / "venv/bin/python")
    run([python, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
         "install", "--no-index", "--no-deps", "--only-binary=:all:", "--require-hashes",
         "--no-cache-dir", "--find-links", str(wheelhouse), "-r", str(payload / "runtime.lock.txt")],
        cwd=release, timeout=300)
    run([python, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check", "check"], cwd=release)
    code = ("import importlib.metadata as m,json,re;"
            "print(json.dumps([(re.sub(r'[-_.]+','-',d.metadata['Name']).lower(),d.version)"
            " for d in m.distributions()]))")
    installed = json.loads(run([python, "-I", "-B", "-c", code], cwd=release, capture=True))
    actual = {name: version for name, version in installed if name not in BOOTSTRAP}
    if actual != pins or len(actual) != sum(name not in BOOTSTRAP for name, _ in installed):
        raise ValueError("installed distributions do not match runtime lock")
    return len(actual)


def verify_canonical(release, doc, *, archive, manifest, signature, key, pin, publisher):
    script = release / "scripts/release/verify-signed-offline-bundle.py"
    if not script.is_file():
        raise ValueError("canonical PF-12C verifier absent")
    python = str(release / "venv/bin/python")
    runner = ("import sys,runpy;"
              "root=sys.argv.pop(1);script=sys.argv.pop(1);sys.path.insert(0,root);"
              "sys.argv[0]=script;runpy.run_path(script,run_name='__main__')")
    result = json.loads(run([python, "-I", "-B", "-c", runner, str(release), str(script),
                             "--archive", str(archive.absolute()), "--manifest", str(manifest.absolute()),
                             "--signature", str(signature.absolute()), "--trusted-public-key", str(key.absolute()),
                             "--expected-public-key-sha256", pin, "--expected-product", "datarelay.control",
                             "--expected-publisher", publisher], cwd=release, capture=True))
    fields = ("product_ref", "release_ref", "version", "publisher_key_ref",
              "manifest_sha256", "artifact_sha256")
    if any(result.get(field) != doc[field] for field in fields):
        raise ValueError("canonical verifier receipt differs from pre-venv verification")
    if not all(result.get(field) is True for field in
               ("signature_verified", "artifact_integrity_verified", "publisher_trust_pin_verified")):
        raise ValueError("canonical verifier did not establish artifact trust")
    if result.get("installation_authorized") is not False:
        raise ValueError("unexpected installation authority")
    return result


def write_receipt(path, data):
    # The receipt belongs to preparation only, not the live install-state.
    fd, name = tempfile.mkstemp(prefix=".prepare-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


RELEASE_LINKS = {
    "venv/bin/python3.12": {"/usr/bin/python3.12", "python"},
    "venv/bin/python": {"/usr/bin/python3.12", "python3.12"},
    "venv/bin/python3": {"python", "python3.12"},
    "venv/lib64": {"lib"},
}


def sealed_tree_manifest(release, *, allow_dangling_links=False):
    """Yield the original canonical seal records, including installed wheels."""
    private_parent(release.parent)
    if release.is_symlink() or not release.is_dir():
        raise ValueError("sealed release missing")
    for path in sorted([release, *release.rglob("*")]):
        info = path.lstat()
        relative = path.relative_to(release).as_posix()
        mode = stat.S_IMODE(info.st_mode)
        if (info.st_uid, info.st_gid) != (os.geteuid(), os.getegid()):
            raise ValueError("sealed release ownership changed")
        if stat.S_ISLNK(info.st_mode):
            target = os.readlink(path)
            if target not in RELEASE_LINKS.get(relative, set()) or (not allow_dangling_links and not path.exists()):
                raise ValueError("sealed release link changed")
            kind, value = "link", target
        elif stat.S_ISDIR(info.st_mode) and mode == 0o755:
            kind, value = "directory", ""
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and mode in (0o644, 0o755):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                observed = os.fstat(stream.fileno())
                if (observed.st_dev, observed.st_ino, observed.st_mode, observed.st_nlink,
                        observed.st_uid, observed.st_gid) != (info.st_dev, info.st_ino,
                        info.st_mode, info.st_nlink, info.st_uid, info.st_gid):
                    raise ValueError("sealed release file changed")
                value = hashlib.file_digest(stream, "sha256").hexdigest()
            kind = "file"
        else:
            raise ValueError("sealed release mode or type changed")
        yield (json.dumps([relative, kind, mode, value], ensure_ascii=True,
                          separators=(",", ":")) + "\n").encode()


def sealed_tree_digest(release):
    """The existing seal format is unchanged; consume canonical records."""
    manifest = hashlib.sha256()
    for record in sealed_tree_manifest(release):
        manifest.update(record)
    return manifest.hexdigest()


def verify_sealed_manifest(stream, expected_sha256, *, required_files=(), remaining_records=None):
    """Verify archived seal evidence without reading or executing a release.

    Trust comes from the pre-existing lifecycle tree digest, never from the
    archive filename or a new self-asserted checksum. Return only requested
    regular-file digests; no executable contents are stored or reconstructed.
    """
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("invalid historical release seal")
    required = set(required_files)
    found = {}
    manifest = hashlib.sha256()
    total = 0
    remaining = iter(remaining_records) if remaining_records is not None else iter(())
    pending = next(remaining,None)
    while True:
        line = stream.readline(16385)
        if not line:
            break
        total += len(line)
        if len(line) > 16384 or total > 256 * 1024 * 1024 or not line.endswith(b"\n"):
            raise ValueError("historical release manifest exceeds limits or is incomplete")
        manifest.update(line)
        if pending == line:
            pending = next(remaining,None)
        row = json.loads(line)
        if not isinstance(row, list) or len(row) != 4 or not isinstance(row[0], str):
            raise ValueError("invalid historical release manifest row")
        name, kind, mode, value = row
        if name in required:
            if name in found or kind != "file" or mode not in (0o644, 0o755) or not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
                raise ValueError("invalid historical release file evidence")
            found[name] = value
    if manifest.hexdigest() != expected_sha256 or set(found) != required or pending is not None:
        raise ValueError("historical release manifest differs from lifecycle seal")
    return found


def seal_release(release):
    """Normalize only the new candidate to the immutable runtime layout.

    The pre-venv extractor deliberately uses private file modes. Service
    processes must be able to read the final root-owned release, without
    any ability to write it. Permit only standard Python venv links.
    Never chmod through a symlink or hardlink.
    """
    private_parent(release.parent)
    entries = [release, *release.rglob("*")]
    for path in entries:
        info = path.lstat()
        if info.st_uid != os.geteuid() or info.st_gid != os.getegid():
            raise ValueError("unexpected release owner or group")
        if stat.S_ISLNK(info.st_mode):
            if os.readlink(path) not in RELEASE_LINKS.get(path.relative_to(release).as_posix(), set()):
                raise ValueError("unexpected release symlink")
            if not path.exists():
                raise ValueError("dangling venv symlink")
        elif stat.S_ISREG(info.st_mode):
            if info.st_nlink != 1 or info.st_mode & 0o7000:
                raise ValueError("unexpected release file link or special mode")
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError("unexpected release file type")
    for path in entries:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            continue
        mode = 0o755 if stat.S_ISDIR(info.st_mode) or info.st_mode & 0o111 else 0o644
        path.chmod(mode)


def prepare_candidate(release, payload, doc, *, archive, manifest, signature,
                      key, pin, publisher, phase_changed=lambda phase: None):
    """Prepare at the final absolute version path, never move a built venv.

    Caller owns the parent and the surrounding transaction, including cleanup
    if this function fails. No existing candidate may be replaced.
    """
    release = release.absolute()
    private_parent(release.parent)
    verifier.reject_links(release)
    if release.name != doc["version"] or release.exists():
        raise ValueError("invalid or existing release candidate")
    verifier.verify_inventory(payload / "release")
    profile = verifier.runtime_profile(payload)
    verifier.require_profile_binding(profile, doc)
    phase_changed("runtime")
    shutil.copytree(payload / "release", release)
    verifier.verify_inventory(release)
    count = install_runtime(release, payload)
    phase_changed("canonical-verification")
    canonical = verify_canonical(release, doc, archive=archive, manifest=manifest,
                                 signature=signature, key=key, pin=pin, publisher=publisher)
    if verifier.runtime_profile(payload) != profile:
        raise ValueError("runtime profile changed during preparation")
    phase_changed("seal")
    seal_release(release)
    evidence = ({"release_tree_sha256": sealed_tree_digest(release),
                 "payload_inventory_sha256": verifier.hash_file(payload / "SHA256SUMS")}
                if profile else {})
    return {"installed_distributions": count, "release_path": str(release),
            "canonical": canonical, **profile, **evidence}


def prepare(*, archive, manifest, signature, key, pin, publisher, out):
    """Build an inactive release in a new private workspace. Never overwrite."""
    out = out.absolute()
    private_parent(out.parent)
    verifier.reject_links(out)
    if out.exists():
        raise FileExistsError("preparation workspace already exists")
    # A retained receipt makes interrupted preparations visible. A caller
    # must not treat a directory or interrupted venv as a prepared release.
    out.mkdir(mode=0o700)
    state = out / "release-preparation.json"
    receipt = {"status": "PREPARING", "phase": "verify", "installation_authorized": False}
    write_receipt(state, receipt)
    release = None
    try:
        with tempfile.TemporaryDirectory(prefix=".verified-", dir=out) as temporary:
            payload = Path(temporary) / "payload"
            doc = verifier.verify(archive, manifest, signature, key, pin, publisher, payload)
            receipt.update(version=doc["version"], artifact_sha256=doc["artifact_sha256"],
                           manifest_sha256=doc["manifest_sha256"], phase="runtime")
            write_receipt(state, receipt)
            # venv shebangs bind the absolute release path. Never move an
            # already-built venv to another release directory.
            releases = out / "releases"
            releases.mkdir(mode=0o700)
            release = releases / doc["version"]
            def phase_changed(phase):
                receipt.update(phase=phase)
                write_receipt(state, receipt)
            result = prepare_candidate(release, payload, doc, archive=archive, manifest=manifest,
                                       signature=signature, key=key, pin=pin, publisher=publisher,
                                       phase_changed=phase_changed)
            receipt.update(status="PREPARED", phase="complete", **result)
        write_receipt(state, receipt)
        return receipt
    except BaseException:
        # Remove only the newly created inactive candidate, never any
        # preexisting release or active pointer. Retain a diagnostic receipt.
        receipt.update(status="FAILED")
        if release is not None and release.exists():
            try:
                shutil.rmtree(release)
            except OSError:
                receipt.update(status="RECOVERY_REQUIRED")
        write_receipt(state, receipt)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "manifest", "signature", "trusted-public-key", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--expected-public-key-sha256", required=True)
    parser.add_argument("--expected-publisher", required=True)
    args = parser.parse_args()
    try:
        receipt = prepare(archive=args.archive, manifest=args.manifest, signature=args.signature,
                          key=args.trusted_public_key, pin=args.expected_public_key_sha256,
                          publisher=args.expected_publisher, out=args.out)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        parser.exit(1, "NATIVE_RELEASE_PREPARATION=FAIL (inspect private preparation receipt)\n")
    print(json.dumps(receipt, sort_keys=True))


if __name__ == "__main__":
    main()
