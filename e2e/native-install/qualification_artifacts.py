"""Run-local test trust for native installer qualification, never release signing."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

PUBLISHER = "datarelay.fixture"
VERSIONS = ("0.0.1", "0.0.2")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def command(*args):
    return subprocess.check_output(args)


def identity():
    # These values bind evidence to its CI run. They are not an authorization
    # credential or an alternative to a genuinely disposable hosted VM.
    sha = os.environ.get("GITHUB_SHA", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if (os.environ.get("GITHUB_REPOSITORY") != "datarelay-labs/datarelay-control"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or not re.fullmatch(r"[0-9a-f]{40}", sha)
            or not run_id.isdecimal() or not attempt.isdecimal()):
        raise ValueError("native qualification requires a bound hosted CI run")
    return {"commit": sha, "run_id": run_id, "attempt": attempt}


def sign(artifact_dir, output, snapshot, context, *, variant="normal"):
    """Copy only validated unsigned artifacts and emit an ephemeral test pin."""
    if variant not in ("normal","migration-failure"):
        raise ValueError("unexpected qualification variant")
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}Z", snapshot):
        raise ValueError("invalid snapshot")
    if output.exists():
        raise FileExistsError("qualification output already exists")
    import shutil
    output.mkdir(mode=0o700)
    rows = {}
    with tempfile.TemporaryDirectory(prefix="native-test-trust-") as private:
        key = Path(private) / "key.pem"
        command("openssl", "genpkey", "-algorithm", "ED25519", "-out", str(key))
        key.chmod(0o600)
        public = output / "test-public.pem"
        command("openssl", "pkey", "-in", str(key), "-pubout", "-out", str(public))
        pin = hashlib.sha256(command("openssl", "pkey", "-pubin", "-in", str(public),
                                    "-outform", "DER")).hexdigest()
        for version in VERSIONS:
            name = f"datarelay-control-native-{version}-noble-amd64.tar.gz"
            source = artifact_dir / version / name
            checksum = source.with_name(name + ".sha256")
            if source.is_symlink() or checksum.is_symlink() or not source.is_file():
                raise ValueError("invalid unsigned qualification artifact")
            sha = digest(source)
            if checksum.read_text().strip() != f"{sha}  {name}":
                raise ValueError("unsigned artifact digest mismatch")
            dest = output / version
            dest.mkdir(mode=0o700)
            archive = dest / name
            shutil.copyfile(source, archive)
            if digest(archive) != sha:
                raise ValueError("artifact changed during copy")
            manifest = dest / (name.removesuffix(".tar.gz") + ".manifest.json")
            doc = {"schema_version": 1, "kind": "product_release",
                   "product_ref": "datarelay.control", "version": version,
                   "publisher_key_ref": PUBLISHER,
                   "release_ref": "control.fixture.noble." + snapshot.lower() + ("."+variant if variant!="normal" and version==VERSIONS[1] else ""),
                   "artifact_filename": name, "artifact_sha256": sha,
                   "artifact_bytes": archive.stat().st_size}
            manifest.write_text(json.dumps(doc, sort_keys=True) + "\n")
            signature = manifest.with_name(manifest.name + ".sig")
            command("openssl", "pkeyutl", "-sign", "-inkey", str(key),
                    "-rawin", "-in", str(manifest), "-out", str(signature))
            rows[version] = {"artifact_sha256": sha, "manifest_sha256": digest(manifest),
                             "signature_sha256": digest(signature)}
    provenance = {"schema_version": 1, "scope": "test-only-not-release", "variant":variant,
                  **context, "snapshot": snapshot, "publisher": PUBLISHER,
                  "public_key_sha256": pin, "bundles": rows}
    (output / "qualification.json").write_text(json.dumps(provenance, sort_keys=True) + "\n")
    return provenance


def verify(directory, context, *, expected_proof=None, expected_pin=None, expected_variant="normal"):
    """Reject stale/cross-run artifacts and unexpected uploaded contents."""
    if directory.is_symlink() or {p.name for p in directory.iterdir()} != {
            *VERSIONS, "test-public.pem", "qualification.json"}:
        raise ValueError("qualification inventory differs")
    proof = directory / "qualification.json"
    if proof.is_symlink() or not proof.is_file():
        raise ValueError("invalid qualification proof")
    if expected_proof is not None and digest(proof) != expected_proof:
        raise ValueError("qualification job proof differs")
    row = json.loads(proof.read_text())
    if (row.get("schema_version") != 1 or row.get("scope") != "test-only-not-release"
            or row.get("publisher") != PUBLISHER
            or expected_variant not in ("normal","migration-failure") or row.get("variant")!=expected_variant
            or any(row.get(k) != v for k, v in context.items())
            or set(row.get("bundles", {})) != set(VERSIONS)):
        raise ValueError("qualification provenance differs")
    public = directory / "test-public.pem"
    if public.is_symlink() or not public.is_file():
        raise ValueError("invalid test public key")
    pin = hashlib.sha256(command("openssl", "pkey", "-pubin", "-in", str(public),
                                 "-outform", "DER")).hexdigest()
    if pin != row["public_key_sha256"] or expected_pin is not None and pin != expected_pin:
        raise ValueError("test key pin differs")
    for version in VERSIONS:
        folder = directory / version
        name = f"datarelay-control-native-{version}-noble-amd64.tar.gz"
        manifest_name = name.removesuffix(".tar.gz") + ".manifest.json"
        names = {name, manifest_name, manifest_name + ".sig"}
        if folder.is_symlink() or {p.name for p in folder.iterdir()} != names:
            raise ValueError("test bundle inventory differs")
        for filename, field in ((name, "artifact_sha256"), (manifest_name, "manifest_sha256"),
                                (manifest_name + ".sig", "signature_sha256")):
            path = folder / filename
            if path.is_symlink() or not path.is_file() or digest(path) != row["bundles"][version][field]:
                raise ValueError("test bundle digest differs")
        manifest = folder / manifest_name
        doc = json.loads(manifest.read_text())
        if (doc["version"] != version or doc["publisher_key_ref"] != PUBLISHER
                or doc["artifact_sha256"] != row["bundles"][version]["artifact_sha256"]
                or doc["artifact_bytes"] != (folder / name).stat().st_size
                or doc["release_ref"]!="control.fixture.noble."+row["snapshot"].lower()+
                   ("."+expected_variant if expected_variant!="normal" and version==VERSIONS[1] else "")):
            raise ValueError("test manifest binding differs")
        command("openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(public),
                "-rawin", "-in", str(manifest), "-sigfile", str(folder / (manifest_name + ".sig")))
    return row


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="op", required=True)
    a = sub.add_parser("sign")
    a.add_argument("unsigned", type=Path)
    a.add_argument("output", type=Path)
    a.add_argument("--snapshot", required=True)
    a.add_argument("--variant", choices=("normal","migration-failure"),default="normal")
    v = sub.add_parser("verify")
    v.add_argument("directory", type=Path)
    v.add_argument("--variant", choices=("normal","migration-failure"),default="normal")
    args = p.parse_args()
    context = identity()
    if args.op == "sign":
        result = sign(args.unsigned, args.output, args.snapshot, context,variant=args.variant)
    else:
        result = verify(args.directory, context,expected_variant=args.variant)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
