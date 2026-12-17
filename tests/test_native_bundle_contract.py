"""Native packaging contracts, independent of installed services."""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_frontend_dist_env_matches_dockerfile_frontend():
    docker = (ROOT / "docker/Dockerfile.frontend").read_text()
    builder = (ROOT / "scripts/native-install/build/build-frontend-dist.sh").read_text()
    for key in ("VITE_OSS_RELEASE_MODE", "VITE_AI_GATEWAY_FOUNDATION"):
        value = re.search(rf"(?m)^ARG {key}=(true|false)$", docker).group(1)
        assert f"export {key}={value}" in builder
    assert "npm ci" in builder and "npm run build" in builder
    assert "sha256sum -c" in builder
    assert "dist/index.html" in builder and "dist/assets" in builder
    assert "docker build" not in builder


def test_release_tree_digest_matches_baked(tmp_path):
    import importlib.util
    import json
    import subprocess

    builder = ROOT / "scripts/native-install/build/stage-build-identity.py"
    spec = importlib.util.spec_from_file_location("stage_build_identity", builder)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("app", "alembic", "native", "docker"):
        (repo / name).mkdir()
    (repo / "app/build_identity.py").write_bytes((ROOT / "app/build_identity.py").read_bytes())
    (repo / "alembic/revision.py").write_text("# migration")
    (repo / "native/Cargo.toml").write_text("# workspace")
    (repo / "docker/Dockerfile.api").write_text("# identity input")
    (repo / "alembic.ini").write_text("[alembic]")
    (repo / "requirements.txt").write_text("fastapi")
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()
    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
    sha = git("rev-parse", "HEAD")
    (repo / "native/generated-wheel.whl").write_bytes(b"not a tracked file")
    (repo / "requirements.txt").write_text("uncommitted change")
    output = tmp_path / "stage"
    result = module.stage(repo, sha, output)
    identity = json.loads((output / "app/BUILD_IDENTITY.json").read_text())
    assert identity["git_sha"] == sha == result["git_sha"]
    assert identity["source_digest"] == result["source_digest"]
    assert identity["git_dirty"] is False
    assert (output / "requirements.txt").read_text() == "fastapi"
    assert not (output / "native/generated-wheel.whl").exists()
    assert not list(output.rglob("__pycache__"))
    assert not list(output.rglob("*.pyc"))
    result2 = module.stage(repo, sha, tmp_path / "stage2")
    assert result2 == result



def test_sbom_missing_metadata_and_version_mismatch_fail_closed(tmp_path):
    import importlib.util
    import json

    spec = importlib.util.spec_from_file_location("verify_sbom", ROOT / "scripts/native-install/build/verify-sbom.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    lock = tmp_path / "runtime.lock.txt"
    lock.write_text("demo==1.2.3 --hash=sha256:" + "a" * 64 + "\n")
    def write(name, value):
        (tmp_path / name).write_text(json.dumps(value))
    write("python.cdx.json", {"components": [{"name": "demo", "version": "1.2.3"}]})
    write("python-licenses.json", [{"name": "demo", "version": "1.2.3", "license": None}])
    write("npm.cdx.json", {"components": [{"name": "local-package", "version": "1"}]})
    result = module.validate(lock, tmp_path)
    assert result["python_lock_coverage"] is True
    assert result["component_inventory_qualified"] is False
    assert result["unknown_python_licenses"] == ["demo"]
    assert result["unknown_npm_licenses"] == ["local-package"]
    write("python-licenses.json", [{"name": "demo", "version": "1.2.3", "license": "MIT"}])
    write("npm.cdx.json", {"components": [{"name": "local-package", "version": "1", "licenses": [{"license": {"id": "MIT"}}]}]})
    assert module.validate(lock, tmp_path)["component_inventory_qualified"] is True
    write("python.cdx.json", {"components": [{"name": "demo", "version": "2.0.0"}]})
    assert module.validate(lock, tmp_path)["python_lock_coverage"] is False


def _runtime_profile_fixture(tmp_path, monkeypatch):
    import hashlib
    import importlib.util

    builder = ROOT / "scripts/native-install/build/stage-runtime-profile.py"
    spec = importlib.util.spec_from_file_location("stage_runtime_profile", builder)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    source, wheels, first = (tmp_path / part for part in ("source", "wheels", "first"))
    for directory in (source / "requirements", wheels, first):
        directory.mkdir(parents=True)
    def wheel(directory, name, version="1.0"):
        path = directory / f"{name.replace('-', '_')}-{version}-py3-none-any.whl"
        path.write_bytes(name.encode())
        return f"{name}=={version} --hash=sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() + "\n"
    base = wheel(wheels, "base-dependency")
    optional = wheel(wheels, "mcp", "2.3.0")
    (source / "requirements/runtime.lock.txt").write_text(base)
    (source / "requirements/mcp-native.lock.txt").write_text(base + optional)
    (source / "requirements-mcp.txt").write_text("mcp==2.3.0\n")
    for name in sorted(module.FIRST_PARTY):
        wheel(first, name)
    for rel in module.MCP_FILES:
        path = source / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture")
    # Native Installer and MCP remain separate branches until integration.
    # Stub the invocation here; actual canonical verifier and offline wheels
    # are exercised in the isolated cross-branch artifact qualification.
    calls = []
    monkeypatch.setattr(module.subprocess, "run", lambda args, **kwargs: calls.append((args, kwargs)))
    return module, source, wheels, first, calls


def test_runtime_profile_default_and_optional(tmp_path, monkeypatch):
    module, source, wheels, first, calls = _runtime_profile_fixture(tmp_path, monkeypatch)
    base, mcp = tmp_path / "base", tmp_path / "mcp"
    assert module.stage(source, [wheels], first, base) == {
        "base": 1, "additional": 0, "first_party": 2, "total": 3}
    assert not calls and not (base / "release").exists()
    assert "mcp" not in module.pins(base / "runtime.lock.txt")
    assert len(list((base / "wheelhouse").glob("*.whl"))) == 3
    assert module.stage(source, [wheels], first, mcp, with_mcp=True) == {
        "base": 1, "additional": 1, "first_party": 2, "total": 4}
    assert len(calls) == 1 and calls[0][1] == {"check": True}
    assert set(module.pins(mcp / "runtime.lock.txt")) == {
        "base-dependency", "mcp", *module.FIRST_PARTY}
    assert len(list((mcp / "wheelhouse").glob("*.whl"))) == 4
    for rel in module.MCP_FILES:
        assert (mcp / "release" / rel).read_bytes() == (source / rel).read_bytes()


def test_runtime_profile_rejects_mismatched_shared_pin(tmp_path, monkeypatch):
    import pytest
    module, source, wheels, first, _ = _runtime_profile_fixture(tmp_path, monkeypatch)
    lock = source / "requirements/mcp-native.lock.txt"
    lock.write_text(lock.read_text().replace("base-dependency==1.0", "base-dependency==2.0"))
    with pytest.raises(ValueError, match="changes native base"):
        module.stage(source, [wheels], first, tmp_path / "out", with_mcp=True)
    assert not (tmp_path / "out").exists()


def test_runtime_profile_rejects_modified_wheel_and_missing_artifact(tmp_path, monkeypatch):
    import pytest
    module, source, wheels, first, _ = _runtime_profile_fixture(tmp_path, monkeypatch)
    (wheels / "base_dependency-1.0-py3-none-any.whl").write_bytes(b"modified")
    with pytest.raises(ValueError, match="missing hash-matched"):
        module.stage(source, [wheels], first, tmp_path / "base")
    assert not (tmp_path / "base").exists()
    (source / module.MCP_FILES[0]).unlink()
    with pytest.raises(ValueError, match="missing optional MCP artifact"):
        module.stage(source, [wheels], first, tmp_path / "mcp", with_mcp=True)
    assert not (tmp_path / "mcp").exists()


def test_runtime_profile_rejects_failed_optional_verifier(tmp_path, monkeypatch):
    import pytest
    import subprocess
    module, source, wheels, first, _ = _runtime_profile_fixture(tmp_path, monkeypatch)
    def reject(*args, **kwargs):
        raise subprocess.CalledProcessError(2, "verifier")
    monkeypatch.setattr(module.subprocess, "run", reject)
    with pytest.raises(subprocess.CalledProcessError):
        module.stage(source, [wheels], first, tmp_path / "out", with_mcp=True)
    assert not (tmp_path / "out").exists()


def test_runtime_profile_rejects_missing_first_party(tmp_path, monkeypatch):
    import pytest
    module, source, wheels, first, _ = _runtime_profile_fixture(tmp_path, monkeypatch)
    next(first.glob("*.whl")).unlink()
    with pytest.raises(ValueError, match="both first-party wheels"):
        module.stage(source, [wheels], first, tmp_path / "out")
    assert not (tmp_path / "out").exists()



def _bundle_assembly_fixture(tmp_path, *, with_mcp):
    """Synthetic component bytes exercise assembly, not OS/wheel qualification."""
    import hashlib
    import importlib.util
    import json
    import subprocess
    import tarfile

    spec = importlib.util.spec_from_file_location(
        "native_bundle_builder", ROOT / "scripts/native-install/build/build-native-bundle.py")
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    repo, wheels, first, debs, sbom, dist = (
        tmp_path / part for part in ("repo", "wheels", "first", "debs", "sbom", "dist"))
    for path in (repo, wheels, first, debs, sbom, dist):
        path.mkdir()

    def write(rel, data):
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
        return path

    def wheel(directory, name):
        path = directory / (name.replace("-", "_") + "-1.0-py3-none-any.whl")
        path.write_bytes(name.encode())
        return path

    def receipt(path):
        return f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"

    def lock(name, path):
        return f"{name}==1.0 --hash=sha256:{receipt(path).split()[0]}\n"

    base, mcp = wheel(wheels, "demo"), wheel(wheels, "mcp")
    security = wheel(first, "datarelay-onprem-security")
    dataplane = wheel(first, "datarelay-dataplane")
    write("vendor/onprem-security/SHA256SUMS", receipt(security))
    dataplane_receipt = tmp_path / "dataplane.SHA256SUMS"
    dataplane_receipt.write_text(receipt(dataplane))
    write("requirements/runtime.lock.txt", lock("demo", base))
    write("requirements/mcp-native.lock.txt", lock("demo", base) + lock("mcp", mcp))
    write("requirements-mcp.txt", "mcp==1.0\n")
    write("scripts/native-install/build/verify-mcp-lock.py",
          "import sys\nassert '--base' in sys.argv and '--optional' in sys.argv\n")
    write("scripts/native-install/preflight.sh", "#!/bin/sh\n")
    write("scripts/release/bootstrap_env_secrets.py", "# fixture\n")
    write("scripts/release/verify-signed-offline-bundle.py", "# fixture\n")
    write("connectors/fixture/manifest.yaml", "id: fixture\n")
    write("templates/fixture.json", "{}\n")
    write("scripts/ops/backup-postgres.sh", "# fixture\n")
    write("packaging/native/systemd/datarelay-control-api.service", "# fixture\n")
    write("packaging/native/mcp/schema-v1.sql", "-- fixture\n")
    write("packaging/native/mcp/datarelay-control-api.service.d/50-native-mcp.conf", "# fixture\n")
    write("app/build_identity.py", (ROOT / "app/build_identity.py").read_text())
    write("alembic/revision.py", "# fixture\n")
    write("native/Cargo.toml", "# fixture\n")
    write("docker/Dockerfile.api", "# fixture\n")
    write("alembic.ini", "[alembic]\n")
    write("requirements.txt", "demo\n")
    write("LICENSE", "fixture only\n")
    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()
    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "fixture")
    sha = git("rev-parse", "HEAD")
    # Untracked source must not appear in the release.
    write("app/untracked.py", "# not committed\n")
    (dist / "index.html").write_text("<html>fixture</html>")
    (dist / "assets").mkdir()
    (dist / "assets/main.js").write_text("fixture")
    if with_mcp:
        (dist / "mcp-consent.html").write_text("<html>consent fixture</html>")
    frontend = tmp_path / f"datarelay-control-frontend-{sha}.tar.gz"
    with tarfile.open(frontend, "w:gz") as archive:
        for path in sorted(dist.iterdir()):
            archive.add(path, arcname=path.name)
    Path(str(frontend) + ".sha256").write_text(receipt(frontend))
    names = ["demo", "datarelay-onprem-security", "datarelay-dataplane"]
    if with_mcp:
        names.append("mcp")
    (sbom / "python.cdx.json").write_text(json.dumps(
        {"components": [{"name": name, "version": "1.0"} for name in names]}))
    (sbom / "python-licenses.json").write_text(json.dumps(
        [{"name": name, "version": "1.0", "license": "fixture"} for name in names]))
    (sbom / "npm.cdx.json").write_text(json.dumps(
        {"components": [{"name": "fixture", "version": "1.0", "licenses": [{"license": {"id": "MIT"}}]}]}))
    (sbom / "THIRD_PARTY_RUST_CRATES.json").write_text("{}")
    index, rows = [], []
    for name in sorted(builder.DEB_PACKAGES):
        path = debs / f"{name}_1.0_amd64.deb"
        path.write_bytes(name.encode())
        digest = receipt(path).split()[0]
        index.append(f"Package: {name}\nVersion: 1.0\nArchitecture: amd64\n"
                     f"Filename: ./{path.name}\nSize: {path.stat().st_size}\nSHA256: {digest}\n")
        rows.append("\t".join((name, "1.0", digest, name, "fixture/copyright")))
    (debs / "Packages").write_text("\n".join(index))
    (sbom / "debs.txt").write_text("\n".join(rows) + "\n")
    (sbom / "debs-snapshot.txt").write_text("20241201T000000Z\n")
    (sbom / "debs-offline-plan.txt").write_text(
        "".join(f"Inst {name} (1.0 localhost [amd64])\n" for name in sorted(builder.DEB_PACKAGES)))
    args = (repo, sha, "1.0.0", frontend, [wheels], first, dataplane_receipt, debs, sbom)
    return builder, args


def test_unsigned_bundle_assembly_exact_identity_and_profiles(tmp_path):
    import json
    import subprocess
    import tarfile
    for with_mcp in (False, True):
        root = tmp_path / str(with_mcp)
        root.mkdir()
        builder, args = _bundle_assembly_fixture(root, with_mcp=with_mcp)
        a = builder.assemble(*args, root / "out1", with_mcp=with_mcp)
        b = builder.assemble(*args, root / "out2", with_mcp=with_mcp)
        assert builder.sha256(a) == builder.sha256(b)
        assert not list(a.parent.glob("*.sig"))
        extract = root / "extract"
        extract.mkdir()
        with tarfile.open(a, "r:gz") as archive:
            builder.extract_regular(archive, extract)
        subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=extract,
                       check=True, capture_output=True)
        subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=extract / "release",
                       check=True, capture_output=True)
        ident = json.loads((extract / "BUILD_IDENTITY.json").read_text())
        assert ident["git_sha"] == args[1]
        assert not (extract / "release/app/untracked.py").exists()
        assert not list((extract / "release").rglob("__pycache__"))
        assert not list((extract / "release").rglob("*.pyc"))
        assert (extract / "release/frontend/dist/index.html").is_file()
        assert (extract / "release/connectors/fixture/manifest.yaml").is_file()
        assert (extract / "release/templates/fixture.json").is_file()
        assert (extract / "release/scripts/ops/backup-postgres.sh").is_file()
        assert (extract / "release/packaging/native/mcp").exists() is with_mcp
        assert (extract / "scripts/packaging/native/mcp").exists() is with_mcp
        assert len(list((extract / "wheelhouse").glob("*.whl"))) == (4 if with_mcp else 3)


def test_unsigned_bundle_rejects_incomplete_or_untrusted_inputs(tmp_path):
    import json
    import pytest
    builder, args = _bundle_assembly_fixture(tmp_path, with_mcp=False)
    repo, sha, version, frontend, wheels, first, receipt, debs, sbom = args
    wrong = frontend.with_name("datarelay-control-frontend-" + "0" * 40 + ".tar.gz")
    with pytest.raises(ValueError, match="different commit"):
        builder.assemble(repo, sha, version, wrong, wheels, first, receipt, debs, sbom, tmp_path / "out")
    frontend_receipt = Path(str(frontend) + ".sha256")
    original_receipt = frontend_receipt.read_text()
    frontend_receipt.write_text("0" * 64 + "  " + frontend.name + "\n")
    with pytest.raises(ValueError, match="artifact checksum mismatch"):
        builder.assemble(*args, tmp_path / "out")
    frontend_receipt.write_text(original_receipt)
    security = next(first.glob("datarelay_onprem_security-*.whl"))
    original_security = security.read_bytes()
    security.write_bytes(b"modified")
    with pytest.raises(ValueError, match="artifact checksum mismatch"):
        builder.assemble(*args, tmp_path / "out")
    security.write_bytes(original_security)
    lock_inventory = sbom / "python-licenses.json"
    original = lock_inventory.read_text()
    rows = json.loads(original)
    rows[0]["license"] = None
    lock_inventory.write_text(json.dumps(rows))
    with pytest.raises(ValueError, match="inventory is not qualified"):
        builder.assemble(*args, tmp_path / "out")
    assert not (tmp_path / "out").exists()
    lock_inventory.write_text(original)
    plan = sbom / "debs-offline-plan.txt"
    original_plan = plan.read_text()
    plan.write_text(original_plan.replace("(1.0 ", "(2.0 ", 1))
    with pytest.raises(ValueError, match="closure receipt"):
        builder.assemble(*args, tmp_path / "out")
    assert not (tmp_path / "out").exists()
    plan.write_text(original_plan)
    next(debs.glob("*.deb")).write_bytes(b"modified")
    with pytest.raises(ValueError, match="deb index mismatch"):
        builder.assemble(*args, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_unsigned_bundle_rejects_links_and_path_traversal(tmp_path):
    import io
    import tarfile
    import pytest
    builder, _ = _bundle_assembly_fixture(tmp_path, with_mcp=False)
    for name, kind in (("../outside", tarfile.REGTYPE), ("link", tarfile.SYMTYPE)):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            info = tarfile.TarInfo(name)
            info.type = kind
            if kind == tarfile.SYMTYPE:
                info.linkname = "/outside"
            archive.addfile(info)
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r") as archive:
            with pytest.raises(ValueError, match="unsafe archive member"):
                builder.extract_regular(archive, tmp_path / "extract")



def _signed_native_fixture(tmp_path, *, with_mcp=False):
    """Ephemeral test key only, never a production or publisher signing key."""
    import hashlib
    import json
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    builder, args = _bundle_assembly_fixture(tmp_path, with_mcp=with_mcp)
    archive = builder.assemble(*args, tmp_path / "package", with_mcp=with_mcp)
    trust = tmp_path / "trust"
    trust.mkdir()
    private = Ed25519PrivateKey.generate()
    pub = private.public_key()
    key = trust / "publisher.pem"
    key.write_bytes(pub.public_bytes(serialization.Encoding.PEM,
                                     serialization.PublicFormat.SubjectPublicKeyInfo))
    pin = hashlib.sha256(pub.public_bytes(serialization.Encoding.DER,
                                          serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
    manifest = archive.parent / "manifest.json"
    sig = archive.parent / "manifest.sig"
    doc = {
        "schema_version": 1, "product_ref": "datarelay.control",
        "release_ref": "control.native.fixture", "version": "1.0.0",
        "kind": "product_release", "artifact_filename": archive.name,
        "artifact_sha256": builder.sha256(archive), "artifact_bytes": archive.stat().st_size,
        "publisher_key_ref": "datarelay.fixture",
    }
    def sign():
        manifest.write_text(json.dumps(doc, sort_keys=True))
        sig.write_bytes(private.sign(manifest.read_bytes()))
    sign()
    return builder, archive, manifest, sig, key, pin, private, doc, sign


def _native_verify_cli(fixture, out, **changes):
    import subprocess
    _, archive, manifest, sig, key, pin, *_ = fixture
    options = {"archive": archive, "manifest": manifest, "signature": sig,
               "trusted-public-key": key, "expected-public-key-sha256": pin,
               "expected-publisher": "datarelay.fixture", "out": out}
    options.update(changes)
    command = ["bash", str(ROOT / "scripts/native-install/verify-native-bundle.sh")]
    for name, value in options.items():
        command.extend(("--" + name, str(value)))
    return subprocess.run(command, capture_output=True, text=True, timeout=30)


def test_native_pre_venv_verifier_matches_pf12c_and_stages(tmp_path):
    import subprocess
    from app.offline.signed_bundle_verifier import verify_signed_offline_bundle
    fixture = _signed_native_fixture(tmp_path)
    _, archive, manifest, sig, key, pin, *_ = fixture
    canonical = verify_signed_offline_bundle(
        archive_path=archive, manifest_path=manifest, signature_path=sig,
        trusted_public_key_path=key, expected_public_key_sha256=pin,
        expected_product_ref="datarelay.control", expected_publisher_key_ref="datarelay.fixture")
    assert not canonical.installation_authorized
    out = tmp_path / "verified"
    result = _native_verify_cli(fixture, out)
    assert result.returncode == 0, result.stderr
    assert "installation not authorized" in result.stdout
    assert (out / "release/VERSION").read_text() == "1.0.0\n"
    subprocess.run(["sha256sum", "-c", "SHA256SUMS"], cwd=out, check=True, capture_output=True)
    assert _native_verify_cli(fixture, out).returncode == 4
    assert (out / "release/VERSION").is_file()


def test_native_pre_venv_verifier_rejects_bad_inputs(tmp_path):
    fixture = _signed_native_fixture(tmp_path)
    _, archive, manifest, sig, key, pin, private, doc, sign = fixture
    out = tmp_path / "verified"
    assert _native_verify_cli(fixture, out, **{"expected-public-key-sha256": "0"*64}).returncode == 4
    alias = key.with_name("alias.pem")
    alias.symlink_to(key)
    assert _native_verify_cli(fixture, out, **{"trusted-public-key": alias}).returncode == 4
    nested = archive.parent / "key.pem"
    nested.write_bytes(key.read_bytes())
    assert _native_verify_cli(fixture, out, **{"trusted-public-key": nested}).returncode == 4
    old = sig.read_bytes()
    sig.write_bytes(b"0"*64)
    assert _native_verify_cli(fixture, out).returncode == 4
    sig.write_bytes(old)
    doc["product_ref"] = "other.product"
    sign()
    assert _native_verify_cli(fixture, out).returncode == 4
    doc["product_ref"] = "datarelay.control"
    sign()
    manifest.write_bytes(manifest.read_bytes().replace(b'"schema_version": 1', b'"schema_version": 1, "schema_version": 1'))
    sig.write_bytes(private.sign(manifest.read_bytes()))
    assert _native_verify_cli(fixture, out).returncode == 4
    sign()
    with archive.open("ab") as stream:
        stream.write(b"tampered")
    assert _native_verify_cli(fixture, out).returncode == 4
    assert not out.exists()


def test_native_pre_venv_verifier_rejects_signed_unsafe_payload(tmp_path):
    import io
    import tarfile
    fixture = _signed_native_fixture(tmp_path)
    builder, archive, _, _, _, _, _, doc, sign = fixture
    out = tmp_path / "verified"
    for kind, name in ((tarfile.REGTYPE, "../outside"), (tarfile.SYMTYPE, "link")):
        with tarfile.open(archive, "w:gz") as tar:
            info = tarfile.TarInfo(name)
            info.type = kind
            if kind == tarfile.SYMTYPE:
                info.linkname = "/outside"
            else:
                info.size = 4
            tar.addfile(info, io.BytesIO(b"test") if info.isfile() else None)
        doc["artifact_sha256"], doc["artifact_bytes"] = builder.sha256(archive), archive.stat().st_size
        sign()
        assert _native_verify_cli(fixture, out).returncode == 4
        assert not out.exists() and not (tmp_path / "outside").exists()


def test_native_pre_venv_verifier_rejects_signed_incomplete_checksum(tmp_path):
    import tarfile
    fixture = _signed_native_fixture(tmp_path)
    builder, archive, _, _, _, _, _, doc, sign = fixture
    unpack = tmp_path / "payload"
    unpack.mkdir()
    with tarfile.open(archive) as tar:
        builder.extract_regular(tar, unpack)
    (unpack / "release/unlisted.txt").write_text("not covered")
    # Outer inventory updated, nested release inventory deliberately stale.
    builder.checksums(unpack)
    changed = tmp_path / "changed.tar.gz"
    builder.write_archive(unpack, changed)
    changed.replace(archive)
    doc["artifact_sha256"], doc["artifact_bytes"] = builder.sha256(archive), archive.stat().st_size
    sign()
    out = tmp_path / "verified"
    assert _native_verify_cli(fixture, out).returncode == 4
    assert not out.exists()



def _noble_collector():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "noble_collector", ROOT / "scripts/native-install/build/collect-noble-debs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_noble_snapshot_sources_and_state_isolated(tmp_path):
    import subprocess
    import pytest
    module = _noble_collector()
    for bad in ("latest", "20240201T000000Z", "20241301T000000Z", "20241201T000000Z\n", "20990101T000000Z"):
        with pytest.raises(ValueError):
            module.snapshot_id(bad)
    snap = module.snapshot_id("20241201T000000Z")
    root = tmp_path / "apt"
    env = module.prepare(root, snap)
    sources = (root / "etc/sources.list").read_text().splitlines()
    assert len(sources) == 3
    assert all("https://snapshot.ubuntu.com/ubuntu/20241201T000000Z/" in line for line in sources)
    assert all("signed-by=" in line and "trusted=yes" not in line for line in sources)
    assert (root / "state/status").read_bytes() == b""
    result = subprocess.run(["apt-config", "dump"], env=env, capture_output=True, text=True, check=True)
    assert f'Dir::State::status "{root}/state/status";' in result.stdout
    assert f'Dir::Etc::sourceparts "{root}/etc/sources";' in result.stdout
    assert f'Dir::Cache::archives "{root}/archives";' in result.stdout
    assert 'Acquire::AllowInsecureRepositories "false";' in result.stdout
    assert 'Acquire::Retries "3";' in result.stdout
    assert "Post-Invoke" not in result.stdout
    local = tmp_path / "debs"
    local.mkdir()
    (local / "Packages").touch()
    offline = module.prepare(tmp_path / "offline", local=local)
    result = subprocess.run(["apt-config", "dump"], env=offline, capture_output=True, text=True, check=True)
    assert 'Acquire::Retries "0";' in result.stdout
    assert "snapshot.ubuntu.com" not in (tmp_path / "offline/etc/sources.list").read_text()


def test_noble_deb_real_index_inventory_and_offline_solver(tmp_path):
    import gzip
    import shutil
    import subprocess
    import pytest
    for command in ("dpkg-deb", "apt-ftparchive", "apt-get"):
        if not shutil.which(command):
            pytest.skip(command + " required for actual local APT fixture")
    module = _noble_collector()
    debs = tmp_path / "debs"
    debs.mkdir()
    names = (*module.PACKAGES, "drc-test-shared-dependency")
    for name in names:
        root = tmp_path / (name + "-fixture")
        (root / "DEBIAN").mkdir(parents=True)
        control = f"Package: {name}\nVersion: 1.0\nArchitecture: all\nMaintainer: Fixture <fixture@example.invalid>\nDescription: synthetic package\n"
        if name == "nginx":
            control += "Depends: drc-test-shared-dependency\n"
        (root / "DEBIAN/control").write_text(control)
        docs = root / "usr/share/doc" / name
        docs.mkdir(parents=True)
        (docs / "copyright").write_text("Synthetic fixture, not distribution metadata.\n")
        subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(root),
                        str(debs / (name + "_1.0_all.deb"))], check=True, capture_output=True)
    with (debs / "Packages").open("wb") as stream:
        subprocess.run(["apt-ftparchive", "packages", "."], cwd=debs, stdout=stream, check=True)
    (debs / "Packages.gz").write_bytes(gzip.compress((debs / "Packages").read_bytes(), mtime=0))
    inventory = tmp_path / "debs.txt"
    assert module.inventory(debs, inventory) == set(names)
    assert len(inventory.read_text().splitlines()) == len(names)
    env = module.prepare(tmp_path / "offline", local=debs)
    module.apt(env, "update", capture=True)
    plan = module.apt(env, "-s", "--no-install-recommends", "install", *module.PACKAGES, capture=True)
    assert module.planned_versions(plan.stdout) == {name: "1.0" for name in names}
    assert (tmp_path / "offline/state/status").read_bytes() == b""
    # Existing installed status is copied, never mutated. A newer installed
    # nginx is not downgraded and the other packages remain resolvable.
    host_status = tmp_path / "host-status"
    installed = ("Package: nginx\nStatus: install ok installed\nPriority: optional\n"
                 "Section: httpd\nInstalled-Size: 1\nMaintainer: Fixture <fixture@example.invalid>\n"
                 "Architecture: all\nVersion: 2.0\nDescription: fixture nginx\n")
    host_status.write_text(installed)
    plan_module = _native_apt_plan()
    result = plan_module.plan(debs, tmp_path, installed_status=host_status)
    assert result["ok"] and result["installation_authorized"] is False
    assert not any(row["package"] == "nginx" for row in result["install_actions"])
    assert host_status.read_text() == installed
    external = plan_module.plan(debs, tmp_path, installed_status=host_status, mode="external")
    assert {row["package"] for row in external["install_actions"]} == {
        "postgresql-client-16", "python3.12-venv"}
    assert not external["installation_authorized"]
    assert host_status.read_text() == installed
    # A genuinely unpacked unrelated package must not be configured by the
    # installer as a hidden side effect of satisfying the required closure.
    pending_status = tmp_path / "pending-status"
    pending = ("Package: drc-unrelated-pending\nStatus: install ok unpacked\n"
               "Priority: optional\nSection: misc\nInstalled-Size: 1\n"
               "Maintainer: Fixture <fixture@example.invalid>\n"
               "Architecture: all\nVersion: 1.0\nDescription: pending fixture\n")
    pending_status.write_text(installed + "\n" + pending)
    pending_env = module.prepare(tmp_path / "pending", local=debs,
                                 installed_status=pending_status)
    module.apt(pending_env, "update", capture=True)
    pending_plan = module.apt(pending_env, "-s", "--no-install-recommends",
                              "install", *module.PACKAGES, capture=True)
    assert "Conf drc-unrelated-pending (1.0" in pending_plan.stdout
    with pytest.raises(ValueError, match="outside the admitted"):
        plan_module.plan(debs, tmp_path, installed_status=pending_status)
    assert pending_status.read_text() == installed + "\n" + pending
    # The installer re-solves the exact local deb files with no download or
    # removals, not just the package names. No host apply is executed.
    import install_packages
    local_files = install_packages.plan_local_files(
        debs, tmp_path, result["install_actions"], installed_status=host_status)
    assert len(local_files) == len(result["install_actions"])
    assert all(p.parent == debs for p in local_files)
    assert host_status.read_text() == installed
    damaged = local_files[0]
    original = damaged.read_bytes()
    damaged.write_bytes(original + b"tamper")
    with pytest.raises(ValueError, match="bytes changed"):
        install_packages.selected_debs(debs, result["install_actions"])
    damaged.write_bytes(original)
    # Remove the only satisfier and regenerate the index; the local solver must fail.
    (debs / "drc-test-shared-dependency_1.0_all.deb").unlink()
    with (debs / "Packages").open("wb") as stream:
        subprocess.run(["apt-ftparchive", "packages", "."], cwd=debs, stdout=stream, check=True)
    (debs / "Packages.gz").write_bytes(gzip.compress((debs / "Packages").read_bytes(), mtime=0))
    env = module.prepare(tmp_path / "missing", local=debs)
    module.apt(env, "update", capture=True)
    with pytest.raises(subprocess.CalledProcessError):
        module.apt(env, "-s", "--no-install-recommends", "install", *module.PACKAGES, capture=True)



def _native_apt_plan():
    import importlib.util
    import sys
    path = ROOT / "scripts/native-install/lib/apt-plan.py"
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location("native_apt_plan", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_native_apt_host_plan_refuses_remove_downgrade_and_unrecognized_actions():
    import pytest
    module = _native_apt_plan()
    assert module.check_plan("Inst example [1:1.0-1] (1:1.0-2 localhost [amd64])\n"
                             "Inst new-package (1.0 localhost [all])\n") == [
        {"package": "example", "previous": "1:1.0-1", "candidate": "1:1.0-2"},
        {"package": "new-package", "previous": None, "candidate": "1.0"}]
    for line in ("Remv example [1.0]", "Purg example [1.0]",
                 "Inst example [2:1.0] (1:9.0 localhost [amd64])",
                 "Inst example unexpected-record"):
        with pytest.raises(ValueError):
            module.check_plan(line)
    with pytest.raises(ValueError, match="only metadata"):
        module.apt({}, "install", "nginx")
    with pytest.raises(ValueError, match="only metadata"):
        module.apt({}, "-s", "--no-install-recommends", "install", "--allow-downgrades")


def test_native_apt_plan_rejects_unadmitted_configuration():
    import pytest
    module = _native_apt_plan()
    approved = "Inst example [1.0] (2.0 localhost [amd64])\n"
    assert module.check_plan(approved + "Conf example (2.0 localhost [amd64])\n") == [
        {"package": "example", "previous": "1.0", "candidate": "2.0"}]
    for extra in (
        "Conf unrelated (1.0 localhost [amd64])",
        "Conf example (1.0 localhost [amd64])",
        "Conf example unexpected-record",
        "Conf example (2.0 localhost [amd64])\nConf example (2.0 localhost [amd64])",
    ):
        with pytest.raises(ValueError):
            module.check_plan(approved + extra)
    with pytest.raises(ValueError):
        module.check_plan("Conf unrelated (1.0 localhost [amd64])")


def test_native_apt_locked_hook_with_actual_apt_and_private_state(tmp_path, monkeypatch):
    """Actual APT lock/protocol, but deliberately abort before any dpkg effect."""
    import shutil
    import subprocess
    import pytest
    monkeypatch.syspath_prepend(str(ROOT / "scripts/native-install/lib"))
    import install_packages as packages
    from native_apt import prepare, apt
    import install_transaction as tx
    for executable in ("dpkg-deb", "apt-ftparchive", "apt-get"):
        if not shutil.which(executable):
            pytest.skip(executable + " required")
    repository = tmp_path / "debs"
    repository.mkdir()
    package = "drc-hook-fixture"
    version = "1:2.0+dfsg~test-2"
    root = tmp_path / "fixture"
    (root / "DEBIAN").mkdir(parents=True)
    (root / "DEBIAN/control").write_text(
        f"Package: {package}\nVersion: {version}\nArchitecture: all\n"
        "Maintainer: Fixture <fixture@example.invalid>\nDescription: fixture\n")
    deb = repository / "fixture.deb"
    subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(root), str(deb)],
                   check=True, capture_output=True)
    with (repository / "Packages").open("wb") as stream:
        subprocess.run(["apt-ftparchive", "packages", "."], cwd=repository,
                       stdout=stream, check=True)
    apt_root = tmp_path / "apt"
    env = prepare(apt_root, local=repository)
    apt(env, "update", capture=True)
    status = apt_root / "state/status"
    marks = apt_root / "state/extended_states"
    policy = tmp_path / "policy-rc.d"
    monkeypatch.setattr(packages, "DPKG_STATUS", status)
    monkeypatch.setattr(packages, "EXTENDED_STATES", marks)
    monkeypatch.setattr(packages, "POLICY", policy)
    actions = [{"package": package, "previous": None, "candidate": version}]
    archives = packages.stage_cached_debs([deb], actions, apt_root / "archives")
    archive = Path(archives[package]["path"])
    assert archive.name == "drc-hook-fixture_1%3a2.0+dfsg~test-2_all.deb"
    before = packages.package_state()
    working_marks = packages.stage_package_marks(
        apt_root / "state", before["extended_states_sha256"])
    state = tmp_path / "receipt"
    receipt = {"schema_version": 2, "status": "APPLYING", "effect_started": True,
               "before_package_state": before, "actions": actions, "archives": archives,
               "working_marks": working_marks, "guards": [], "directories": []}
    tx.atomic_json(state, receipt)
    hook_args = packages.apt_hook_args(tmp_path, state, tmp_path)
    hook = tmp_path / "apt-effect-admission"
    # Substitute only private state/guard paths in the fixture.
    # /bin/false replaces dpkg, allowing actual APT pre/post hooks without
    # any package installation or maintainer script effects.
    bindings = ("import install_packages as packages\n"
                f"packages.DPKG_STATUS = Path({str(status)!r})\n"
                f"packages.EXTENDED_STATES = Path({str(marks)!r})\n"
                f"packages.POLICY = Path({str(policy)!r})\n")
    hook.write_text(hook.read_text().replace(
        "from install_packages import apply_guard_hook",
        bindings + "from install_packages import apply_guard_hook"))
    cleanup = tmp_path / "apt-effect-cleanup"
    cleanup.write_text(cleanup.read_text().replace(
        "from install_packages import restore_guard_hook",
        bindings + "from install_packages import restore_guard_hook"))
    args = packages.apt_args([deb], simulate=False)
    args[1:1] = ["-o", "Dir::Bin::dpkg=/bin/false",
                 "-o", "Dir::State::extended_states=" + working_marks["path"], *hook_args]
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode != 0
    assert "Sub-process /bin/false returned an error code" in result.stderr, result.stderr
    verified = tx.read_json(state)
    assert verified["lock_verified"] is True
    assert verified["guards_restored"] is True
    assert verified["host_marks_verified"] is True
    assert verified["guards"][0]["path"] == str(policy)
    assert not policy.exists()
    assert packages.package_state() == before
    # A change while waiting for APT admission must reject before publishing
    # any guard; use a valid APT mark paragraph for the private fixture.
    tx.atomic_json(state, receipt)
    marks.write_text("Package: unrelated\nArchitecture: amd64\nAuto-Installed: 1\n\n")
    changed = packages.package_state()
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode != 0
    assert "NATIVE_APT_LOCKED_ADMISSION=FAIL" in result.stderr
    assert not tx.read_json(state).get("lock_verified")
    assert not policy.exists()
    assert packages.package_state() == changed


@pytest.mark.parametrize("operator_drift", [False, True])
def test_native_apt_success_preserves_existing_marks_with_private_bookkeeping(tmp_path, monkeypatch, operator_drift):
    """Real APT success with a private fake dpkg; no host package effects."""
    import shutil
    import subprocess
    import pytest
    monkeypatch.syspath_prepend(str(ROOT / "scripts/native-install/lib"))
    import install_packages as packages
    import install_transaction as tx
    from native_apt import prepare, apt
    for executable in ("dpkg-deb", "apt-ftparchive", "apt-get"):
        if not shutil.which(executable):
            pytest.skip(executable + " required")
    repository = tmp_path / "debs"
    repository.mkdir()
    names = ("drc-mark-auto", "drc-mark-manual", "drc-mark-new")
    def control(name, version):
        return (f"Package: {name}\nVersion: {version}\nArchitecture: all\n"
                "Maintainer: Fixture <fixture@example.invalid>\nDescription: fixture\n")
    actions = [{"package": name, "previous": "1.0" if name != names[2] else None,
                "candidate": "2.0"} for name in names]
    for row in actions:
        name = row["package"]
        root = tmp_path / name
        (root / "DEBIAN").mkdir(parents=True)
        (root / "DEBIAN/control").write_text(control(name, "2.0"))
        subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(root),
                        str(repository / (name + ".deb"))], check=True, capture_output=True)
    with (repository / "Packages").open("wb") as stream:
        subprocess.run(["apt-ftparchive", "packages", "."], cwd=repository,
                       stdout=stream, check=True)
    apt_root = tmp_path / "apt"
    env = prepare(apt_root, local=repository)
    status = apt_root / "state/status"
    marks = apt_root / "state/extended_states"
    status.write_text("".join(control(name, "1.0") + "Status: install ok installed\n\n"
                              for name in names[:2]))
    original_marks = "Package: drc-mark-auto\nArchitecture: amd64\nAuto-Installed: 1\n\n"
    marks.write_text(original_marks)
    apt(env, "update", capture=True)
    monkeypatch.setattr(packages, "DPKG_STATUS", status)
    monkeypatch.setattr(packages, "EXTENDED_STATES", marks)
    policy = tmp_path / "policy-rc.d"
    monkeypatch.setattr(packages, "POLICY", policy)
    before = packages.package_state()
    files = packages.selected_debs(repository, actions)
    archives = packages.stage_cached_debs(files, actions, apt_root / "archives")
    working = packages.stage_package_marks(apt_root / "state", before["extended_states_sha256"])
    receipt = {"schema_version": 2, "status": "APPLYING", "effect_started": True,
               "before_package_state": before, "actions": actions, "archives": archives,
               "working_marks": working, "guards": [], "directories": []}
    state = tmp_path / "receipt"
    tx.atomic_json(state, receipt)
    hooks = packages.apt_hook_args(tmp_path, state, tmp_path)
    bindings = ("import install_packages as packages\n"
                f"packages.DPKG_STATUS = Path({str(status)!r})\n"
                f"packages.EXTENDED_STATES = Path({str(marks)!r})\n"
                f"packages.POLICY = Path({str(policy)!r})\n")
    for filename, entry in (("apt-effect-admission", "apply_guard_hook"),
                            ("apt-effect-cleanup", "restore_guard_hook")):
        hook = tmp_path / filename
        anchor = "from install_packages import " + entry
        hook.write_text(hook.read_text().replace(anchor, bindings + anchor))
    # Fake dpkg records only fixture status, never invokes a host package
    # manager. APT itself successfully performs selection bookkeeping.
    fake = tmp_path / "fake-dpkg"
    final_status = "".join(control(name, "2.0") + "Status: install ok installed\n\n"
                           for name in names)
    fake.write_text("#!/usr/bin/python3\nimport sys\nfrom pathlib import Path\n"
                    "if '--unpack' in sys.argv or '--configure' in sys.argv:\n"
                    f"    assert Path({str(policy)!r}).is_file()\n"
                    f"    Path({str(status)!r}).write_text({final_status!r})\n")
    if operator_drift:
        with fake.open("a") as stream:
            stream.write(f"    Path({str(marks)!r}).write_text('operator drift')\n")
    fake.chmod(0o700)
    args = packages.apt_args(files, simulate=False)
    args[1:1] = ["-o", "Dir::Bin::dpkg=" + str(fake),
                 "-o", "Dir::State::extended_states=" + working["path"], *hooks]
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=15)
    verified = tx.read_json(state)
    assert verified["lock_verified"] and verified["guards_restored"]
    assert not policy.exists()
    assert status.read_text() == final_status
    if operator_drift:
        assert result.returncode != 0
        assert "NATIVE_APT_LOCKED_CLEANUP=FAIL" in result.stderr
        assert not verified.get("host_marks_verified")
        assert marks.read_text() == "operator drift"
        return
    assert result.returncode == 0, result.stderr
    assert verified["host_marks_verified"]
    # APT reclassified the explicit auto-installed upgrade as manual in
    # its working state, but the existing host mark is still byte-identical.
    assert Path(working["path"]).read_text() != original_marks
    assert marks.read_text() == original_marks
    auto = subprocess.run(["/usr/bin/apt-mark", "showauto"], env=env,
                          check=True, capture_output=True, text=True)
    manual = subprocess.run(["/usr/bin/apt-mark", "showmanual"], env=env,
                            check=True, capture_output=True, text=True)
    assert names[0] in auto.stdout.splitlines()
    assert set(names[1:]) <= set(manual.stdout.splitlines())


def _release_preparation():
    import importlib.util
    path = ROOT / "scripts/native-install/lib/prepare-release.py"
    spec = importlib.util.spec_from_file_location("native_release_preparation", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _prepare_inputs(fixture, out):
    _, archive, manifest, signature, key, pin, *_ = fixture
    return dict(archive=archive, manifest=manifest, signature=signature, key=key,
                pin=pin, publisher="datarelay.fixture", out=out)


def test_prepare_release_refuses_untrusted_and_existing_workspace(tmp_path):
    import json
    import pytest
    fixture = _signed_native_fixture(tmp_path)
    module = _release_preparation()
    out = tmp_path / "prepare"
    inputs = _prepare_inputs(fixture, out)
    inputs["pin"] = "0" * 64
    with pytest.raises(ValueError):
        module.prepare(**inputs)
    receipt = json.loads((out / "release-preparation.json").read_text())
    assert receipt["status"] == "FAILED" and receipt["phase"] == "verify"
    assert not (out / "releases").exists()
    with pytest.raises(FileExistsError):
        module.prepare(**_prepare_inputs(fixture, out))
    assert receipt == json.loads((out / "release-preparation.json").read_text())


def test_prepare_release_failure_cleans_only_new_inactive_candidate(tmp_path, monkeypatch):
    import json
    import pytest
    fixture = _signed_native_fixture(tmp_path)
    module = _release_preparation()
    prior = tmp_path / "prior"
    prior.mkdir()
    (prior / "retained").write_text("operator data")
    out = tmp_path / "prepare"
    def fail(release, payload):
        (release / "venv").mkdir()
        raise RuntimeError("injected install failure")
    monkeypatch.setattr(module, "install_runtime", fail)
    with pytest.raises(RuntimeError, match="injected"):
        module.prepare(**_prepare_inputs(fixture, out))
    receipt = json.loads((out / "release-preparation.json").read_text())
    assert receipt["status"] == "FAILED" and receipt["phase"] == "runtime"
    assert not (out / "releases/1.0.0").exists()
    assert (prior / "retained").read_text() == "operator data"
    assert not (out / "current").exists()


def test_prepare_release_rejects_nonliteral_or_duplicate_lock(tmp_path):
    import pytest
    module = _release_preparation()
    lock = tmp_path / "runtime.lock.txt"
    good = "package==1.0 --hash=sha256:" + "a" * 64 + "\n"
    lock.write_text(good)
    assert module.lock_versions(lock) == {"package": "1.0"}
    for bad in (good + good, "--index-url https://example.invalid\n",
                "name @ https://example.invalid/file.whl\n",
                good.replace("package", "pip"), "package>=1.0\n"):
        lock.write_text(bad)
        with pytest.raises(ValueError):
            module.lock_versions(lock)


def test_prepare_release_canonical_failure_and_success_receipt(tmp_path, monkeypatch):
    import json
    import pytest
    fixture = _signed_native_fixture(tmp_path)
    module = _release_preparation()
    monkeypatch.setattr(module, "install_runtime", lambda release, payload: 3)
    def fail(*args, **kwargs):
        raise ValueError("canonical mismatch")
    monkeypatch.setattr(module, "verify_canonical", fail)
    out = tmp_path / "failed"
    with pytest.raises(ValueError, match="canonical mismatch"):
        module.prepare(**_prepare_inputs(fixture, out))
    receipt = json.loads((out / "release-preparation.json").read_text())
    assert receipt["phase"] == "canonical-verification" and receipt["status"] == "FAILED"
    assert not (out / "releases/1.0.0").exists()
    monkeypatch.setattr(module, "verify_canonical", lambda *a, **k: {"installation_authorized": False})
    out = tmp_path / "success"
    result = module.prepare(**_prepare_inputs(fixture, out))
    assert result["status"] == "PREPARED" and result["installed_distributions"] == 3
    assert result["installation_authorized"] is False
    assert (out / "releases/1.0.0/connectors/fixture/manifest.yaml").is_file()
    assert not (out / "current").exists()
    assert result == json.loads((out / "release-preparation.json").read_text())



def test_release_sealing_normalizes_runtime_permissions_without_following_links(tmp_path):
    import os
    import stat
    import pytest
    module = _release_preparation()
    release = tmp_path / "release"
    release.mkdir(mode=0o700)
    source = release / "source.py"
    source.write_text("data")
    source.chmod(0o600)
    executable = release / "tool"
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o700)
    outside = tmp_path / "outside"
    outside.write_text("preserve")
    outside.chmod(0o600)
    alias = release / "alias"
    alias.symlink_to(outside)
    with pytest.raises(ValueError, match="unexpected release symlink"):
        module.seal_release(release)
    assert stat.S_IMODE(outside.stat().st_mode) == 0o600
    alias.unlink()
    os.link(outside, alias)
    with pytest.raises(ValueError, match="link or special mode"):
        module.seal_release(release)
    alias.unlink()
    (release / "venv/bin").mkdir(parents=True)
    (release / "venv/bin/python3.12").symlink_to("/usr/bin/python3.12")
    (release / "venv/bin/python").symlink_to("python3.12")
    module.seal_release(release)
    assert stat.S_IMODE(release.stat().st_mode) == 0o755
    assert stat.S_IMODE(source.stat().st_mode) == 0o644
    assert stat.S_IMODE(executable.stat().st_mode) == 0o755
    assert (release / "venv/bin/python").readlink() == Path("python3.12")
    assert stat.S_IMODE(outside.stat().st_mode) == 0o600


def test_sealed_release_fingerprint_detects_runtime_drift(tmp_path):
    module = _release_preparation()
    release = tmp_path / "release"
    release.mkdir(mode=0o700)
    (release / "venv").mkdir()
    wheel_file = release / "venv" / "runtime.py"
    wheel_file.write_text("original")
    module.seal_release(release)
    initial = module.sealed_tree_digest(release)
    assert module.sealed_tree_digest(release) == initial
    wheel_file.write_text("modified")
    assert module.sealed_tree_digest(release) != initial
    wheel_file.write_text("original")
    assert module.sealed_tree_digest(release) == initial
    wheel_file.chmod(0o666)
    with pytest.raises(ValueError, match="mode or type"):
        module.sealed_tree_digest(release)
    assert wheel_file.stat().st_mode & 0o777 == 0o666
    wheel_file.chmod(0o644)
    (release / "unexpected").symlink_to(wheel_file)
    with pytest.raises(ValueError, match="link changed"):
        module.sealed_tree_digest(release)


def test_historical_release_manifest_proves_files_after_tree_absence(tmp_path):
    import hashlib
    import io
    import shutil
    module = _release_preparation()
    release = tmp_path / "1.2.3"
    release.mkdir(mode=0o755)
    unit = release / "unit.service"
    unit.write_bytes(b"fixture unit")
    unit.chmod(0o644)
    seal = module.sealed_tree_digest(release)
    manifest = b"".join(module.sealed_tree_manifest(release))
    assert hashlib.sha256(manifest).hexdigest() == seal
    # Only this test-owned fixture is removed; no host release is touched.
    shutil.rmtree(release)
    assert module.verify_sealed_manifest(io.BytesIO(manifest), seal, required_files=["unit.service"]) == {
        "unit.service": hashlib.sha256(b"fixture unit").hexdigest()}
    for damaged in (manifest[:-1], manifest.replace(b"unit.service", b"fake.service"), manifest + b"[]\n"):
        with pytest.raises(ValueError):
            module.verify_sealed_manifest(io.BytesIO(damaged), seal, required_files=["unit.service"])
    with pytest.raises(ValueError):
        module.verify_sealed_manifest(io.BytesIO(manifest), seal, required_files=["missing.service"])

@pytest.mark.parametrize("case",["known","unknown-python","unknown-npm","changed-version","lock-mismatch","non-hosted","duplicate"])
def test_private_fixture_inventory_is_separate_from_strict_release(tmp_path,monkeypatch,case):
    import importlib.util,json
    spec=importlib.util.spec_from_file_location("fixture_sbom",ROOT/"scripts/native-install/build/verify-sbom.py")
    m=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    for k,v in {"GITHUB_SHA":"a"*40,"GITHUB_REF":"refs/heads/feat/control-native-install-20261212",
                "GITHUB_REPOSITORY":"datarelay-labs/datarelay-control","RUNNER_ENVIRONMENT":"github-hosted",
                "GITHUB_RUN_ID":"1","GITHUB_RUN_ATTEMPT":"1"}.items(): monkeypatch.setenv(k,v)
    if case=="non-hosted": monkeypatch.setenv("RUNNER_ENVIRONMENT","self-hosted")
    name="unknown" if case=="unknown-python" else "datarelay-onprem-security"
    version="0.10.0.dev1" if case=="changed-version" else "0.10.0.dev0"
    lock=tmp_path/"runtime.lock.txt"
    lock.write_text(f"{name}=={version} --hash=sha256:"+"a"*64+"\n")
    py=[{"name":name,"version":version}]
    if case=="duplicate": py+=py
    npm=[{"name":"other" if case=="unknown-npm" else "@datarelay-labs/ui","version":"0.1.0-rc.50"}]
    for filename,data in (
        ("python.cdx.json",{"components":py}),
        ("python-licenses.json",[{"name":name,"version":"9.9.9" if case=="lock-mismatch" else version,"license":None}]),
        ("npm.cdx.json",{"components":npm})):
        (tmp_path/filename).write_text(json.dumps(data))
    strict=m.validate(lock,tmp_path)
    assert strict["component_inventory_qualified"] is False and strict["private_fixture_admitted"] is False
    if case=="non-hosted":
        with pytest.raises(ValueError,match="hosted"): m.validate(lock,tmp_path,test_only=True)
        return
    report=m.validate(lock,tmp_path,test_only=True)
    assert report["private_fixture_admitted"] is (case=="known")
    assert report["component_inventory_qualified"] is False and report["release_eligible"] is False
    assert report["unknown_python_licenses"]==[name]
    assert report["unknown_npm_licenses"]==[npm[0]["name"]]


@pytest.mark.parametrize("ref,event,runner,repository,commit,expected", [
    ("feat/control-native-install-20261212","push","github-hosted","datarelay-labs/datarelay-control","a",True),
    ("integration/control-native-mcp-rust-20261217","workflow_dispatch","github-hosted","datarelay-labs/datarelay-control","a",True),
    ("integration/control-native-mcp-rust-20261217","push","github-hosted","datarelay-labs/datarelay-control","a",False),
    ("integration/control-native-mcp-rust-20261217","pull_request","github-hosted","datarelay-labs/datarelay-control","a",False),
    ("integration/control-native-mcp-rust-20261217","workflow_dispatch","self-hosted","datarelay-labs/datarelay-control","a",False),
    ("integration/control-native-mcp-rust-20261217","workflow_dispatch","github-hosted","other/repo","a",False),
    ("integration/control-native-mcp-rust-20261217","workflow_dispatch","github-hosted","datarelay-labs/datarelay-control","b",False),
    ("integration/other","workflow_dispatch","github-hosted","datarelay-labs/datarelay-control","a",False),
])
def test_private_fixture_context_matches_explicit_native_lanes(monkeypatch,ref,event,runner,repository,commit,expected):
    import importlib.util
    spec=importlib.util.spec_from_file_location("fixture_sbom_lane",ROOT/"scripts/native-install/build/verify-sbom.py")
    m=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    for key,value in {"GITHUB_SHA":"a"*40,"GITHUB_REF":"refs/heads/"+ref,
                      "GITHUB_EVENT_NAME":event,"RUNNER_ENVIRONMENT":runner,
                      "GITHUB_REPOSITORY":repository,"GITHUB_RUN_ID":"1",
                      "GITHUB_RUN_ATTEMPT":"1"}.items():
        monkeypatch.setenv(key,value)
    assert m.hosted_fixture_context(commit*40) is expected


@pytest.mark.parametrize("case",["fixture","production","wrong-reference","wrong-version","unadmitted"])
def test_test_only_inventory_scope_cannot_be_relabeled(tmp_path,case):
    import importlib.util,json
    spec=importlib.util.spec_from_file_location("scope_verify",ROOT/"scripts/native-install/lib/verify-bundle.py")
    m=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    (tmp_path/"sbom").mkdir()
    (tmp_path/"sbom/component-inventory-validation.json").write_text(json.dumps({
        "test_only":True,"private_fixture_admitted":case!="unadmitted","release_eligible":False,
        "python_lock_coverage":True,"component_inventory_qualified":False}))
    doc={"publisher_key_ref":"production.publisher" if case=="production" else "datarelay.fixture",
         "release_ref":"production.release" if case=="wrong-reference" else "control.fixture.noble.snapshot",
         "version":"1.0.0" if case=="wrong-version" else "0.0.1"}
    if case=="fixture": m.verify_inventory_scope(tmp_path,doc)
    else:
        with pytest.raises(ValueError,match="test-only"): m.verify_inventory_scope(tmp_path,doc)


def test_signed_optional_runtime_profile_binds_inactive_preparation(tmp_path, monkeypatch):
    import hashlib
    fixture = _signed_native_fixture(tmp_path, with_mcp=True)
    module = _release_preparation()
    _, archive, manifest, signature, key, pin, *_ = fixture
    payload = tmp_path / "verified"
    doc = module.verifier.verify(archive, manifest, signature, key, pin, "datarelay.fixture", payload)
    expected = {"runtime_profile": "mcp", "runtime_profile_lock_sha256":
                hashlib.sha256((payload / "runtime.lock.txt").read_bytes()).hexdigest()}
    assert module.verifier.runtime_profile(payload) == expected
    assert all(doc[k] == v for k, v in expected.items())
    monkeypatch.setattr(module, "install_runtime", lambda *a: 4)
    monkeypatch.setattr(module, "verify_canonical", lambda *a, **k: {"installation_authorized": False})
    result = module.prepare(**_prepare_inputs(fixture, tmp_path / "prepare"))
    assert all(result[k] == v for k, v in expected.items())
    assert result["status"] == "PREPARED" and result["installation_authorized"] is False
    assert result["release_tree_sha256"] == module.sealed_tree_digest(Path(result["release_path"]))
    assert result["payload_inventory_sha256"] == hashlib.sha256((payload / "SHA256SUMS").read_bytes()).hexdigest()
    assert not (tmp_path / "prepare/current").exists()
    parent = tmp_path / "other"
    parent.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="profile differs"):
        module.prepare_candidate(parent / doc["version"], payload,
            {k: v for k, v in doc.items() if k not in expected},
            archive=archive, manifest=manifest, signature=signature, key=key, pin=pin,
            publisher="datarelay.fixture")
    assert not list(parent.iterdir())


@pytest.mark.parametrize("case", ["base", "mcp", "partial", "mismatch", "no-lock-mcp", "consent",
    "fixture-only", "strict-fail", "no-report", "extra-artifact", "duplicate-pin", "symlink"])
def test_runtime_profile_exact_artifact_and_strict_inventory_boundary(tmp_path, case):
    import json
    module = _release_preparation().verifier
    lock = tmp_path / "runtime.lock.txt"
    line = "demo==1.0 --hash=sha256:" + "a" * 64 + "\n"
    sdk = "mcp==2.3.0 --hash=sha256:" + "b" * 64 + "\n"
    lock.write_text(line + (sdk if case not in ("base", "no-lock-mcp") else ""))
    for rel in ("frontend-dist/mcp-consent.html", "release/frontend/dist/mcp-consent.html"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("consent")
    if case == "base":
        assert module.runtime_profile(tmp_path) == {}
        return
    for prefix in ("release", "scripts"):
        for rel in module.MCP_ARTIFACTS:
            p = tmp_path / prefix / "packaging/native/mcp" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("fixture")
    report = tmp_path / "sbom/component-inventory-validation.json"
    report.parent.mkdir()
    if case != "no-report":
        report.write_text(json.dumps({"test_only": case == "fixture-only",
            "component_inventory_qualified": case != "strict-fail", "python_lock_coverage": True}))
    directory = tmp_path / "scripts/packaging/native/mcp"
    schema = directory / "schema-v1.sql"
    if case == "partial":
        schema.unlink()
    elif case == "mismatch":
        schema.write_text("other")
    elif case == "consent":
        (tmp_path / "frontend-dist/mcp-consent.html").write_text("other")
    elif case == "extra-artifact":
        (directory / "extra").write_text("other")
    elif case == "duplicate-pin":
        lock.write_text(line + sdk + sdk)
    elif case == "symlink":
        schema.unlink()
        schema.symlink_to(tmp_path / "release/packaging/native/mcp/schema-v1.sql")
    if case == "mcp":
        assert module.runtime_profile(tmp_path)["runtime_profile"] == "mcp"
    else:
        with pytest.raises((ValueError, OSError)):
            module.runtime_profile(tmp_path)


@pytest.fixture
def mcp_initial_backend(tmp_path, monkeypatch):
    """Real signed synthetic archive; no host package/service/schema effects."""
    monkeypatch.syspath_prepend(str(ROOT / "scripts/native-install/lib"))
    import install_host as host
    fixture = _signed_native_fixture(tmp_path, with_mcp=True)
    _, archive, manifest, signature, key, pin, *_ = fixture
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    payload = workspace / "verified"
    trust = dict(archive=archive, manifest=manifest, signature=signature, key=key,
                 pin=pin, publisher="datarelay.fixture")
    doc = host.prepare.verifier.verify(out=payload, **trust)
    plan = dict(mode="dedicated", http_port=18080, https_port=18443, pg_port=55433,
                api_port=18000, server_name="control.example.invalid", shared_nginx_ports=[],
                packages=[], installation_authorized=False, requires_activation_checks=["fixture"],
                **host.prepare.verifier.profile_evidence(doc))
    root, state, etc = (tmp_path / name for name in ("host", "state", "etc"))
    monkeypatch.setattr(host, "ROOT", root)
    monkeypatch.setattr(host.services, "ROOT", root)
    monkeypatch.setattr(host, "STATE", state)
    monkeypatch.setattr(host, "ETC", etc)
    for keyname in ("RUNTIME", "LOG", "LEGACY_LOG", "PGDATA", "PGCONF"):
        monkeypatch.setattr(host, keyname, tmp_path / keyname.lower())
    monkeypatch.setattr(host, "account_absent", lambda: None)
    # The product backend requires root; all effects below use private
    # fixture paths. Avoid altering euid checks in shared file primitives.
    real_geteuid = host.os.geteuid
    with monkeypatch.context() as scoped:
        scoped.setattr(host.os, "geteuid", lambda: 0)
        backend = host.McpCapableFreshHost(payload, workspace, doc, plan, trust)
    assert host.os.geteuid() == real_geteuid()
    assert not backend.units.with_mcp
    return host, backend, root, state, etc, doc, plan, trust


def test_mcp_initial_reauthentication_and_confirmation(mcp_initial_backend, monkeypatch):
    host, backend, root, state, etc, doc, plan, trust = mcp_initial_backend
    with pytest.raises(ValueError, match="confirmation"):
        backend.execute(confirm="INSTALL", expected_plan_sha256=host.plan_digest(plan))
    with pytest.raises(ValueError, match="confirmation"):
        backend.execute(confirm="INSTALL_MCP_CAPABLE_BASE", expected_plan_sha256="0"*64)
    assert not root.exists()
    backend._reauthenticate()
    signature = trust["signature"]
    original = signature.read_bytes()
    signature.write_bytes(b"0"*64)
    with pytest.raises((ValueError, RuntimeError, OSError)):
        backend._reauthenticate()
    signature.write_bytes(original)
    assert not root.exists()
    assert not etc.exists()


def test_mcp_initial_receipt_commit_and_readback(mcp_initial_backend, monkeypatch):
    host, backend, root, state, etc, doc, plan, trust = mcp_initial_backend
    import install_transaction as tx
    backend._reauthenticate()
    backend.begin()
    (root / "releases").mkdir()
    state.mkdir()
    monkeypatch.setattr(backend, "verify_directory", lambda path: host.identity(path))
    monkeypatch.setattr(host.prepare, "install_runtime", lambda *a: 4)
    canonical = {key:doc[key] for key in ("version", "artifact_sha256", "manifest_sha256")}
    canonical.update(signature_verified=True, artifact_integrity_verified=True,
                     publisher_trust_pin_verified=True, installation_authorized=False)
    monkeypatch.setattr(host.prepare, "verify_canonical", lambda *a, **kw: canonical)
    assert backend.prepare_release()
    prepared = backend.read()["runtime_preparation"]
    assert prepared["release_path"] == str(backend.release)
    assert prepared["installation_authorized"] is False
    assert prepared["release_tree_sha256"] == host.prepare.sealed_tree_digest(backend.release)
    assert not (root / "current").exists()
    owned = host.exclusive_file(state, "install-state.json", b'{"status":"INSTALLING"}',
        uid=host.os.geteuid(), gid=host.os.getegid(), mode=0o600)
    backend.update(state_file=owned,
        directories={str(state): {"status":"CREATED", "identity":host.identity(state)}})
    for name in (".install-packages.json", ".install-units.json", ".install-nginx.json"):
        tx.atomic_json(root / name, {"fixture": name})
    monkeypatch.setattr(backend, "collect_install_evidence", lambda: ["fixture"])
    # Exercise the real install-state projection and transaction commit,
    # with the other host effects deliberately substituted.
    steps = [tx.Step(name, lambda: True, lambda: True) for name in tx.PHASES[:-1]]
    steps.append(tx.Step("install-state", backend.install_state, lambda: True))
    assert tx.execute(root, version=doc["version"], digest=doc["artifact_sha256"],
        mode=plan["mode"], plan_digest=host.plan_digest(plan), steps=steps) == 0
    record = host.committed_install_record(root, state)
    assert record["initial_api_profile"] == "base"
    assert record["runtime_profile"] == "mcp"
    assert record["runtime_preparation_sha256"] == host.projection_digest(prepared)
    assert host.committed_mcp_preparation(record, backend.read()) == prepared
    assert not etc.exists()
    for field, value in (("release_tree_sha256", "0"*64),
                         ("installation_authorized", True),
                         ("runtime_profile_lock_sha256", "0"*64)):
        original = backend.read()
        tampered = {**prepared, field:value}
        backend.update(runtime_preparation=tampered)
        with pytest.raises(tx.RecoveryRequired):
            host.committed_install_record(root, state)
        backend.save(original)
    assert host.committed_install_record(root, state) == record
    # A fresh interpreter can reattach using the original authenticated
    # artifact even after the optional resource receipts exist.
    tx.atomic_json(root / ".install-mcp-config.json", {"fixture": "existing"})
    initialize = host.McpCapableFreshHost._initialize_mcp
    def initialize_fixture(self, *args, **kwargs):
        with monkeypatch.context() as scoped:
            scoped.setattr(host.os, "geteuid", lambda: 0)
            return initialize(self, *args, **kwargs)
    monkeypatch.setattr(host.McpCapableFreshHost, "_initialize_mcp", initialize_fixture)
    attached = host.McpCapableFreshHost.attach_committed(backend.payload, backend.workspace, doc, plan, trust)
    assert attached.read() == backend.read()
    with pytest.raises(tx.RecoveryRequired, match="cannot install"):
        attached.execute(confirm="INSTALL_MCP_CAPABLE_BASE", expected_plan_sha256=host.plan_digest(plan))
    with pytest.raises(tx.RecoveryRequired, match="cannot recover"):
        attached.recover(confirm="RECOVER_MCP_CAPABLE_BASE", expected_plan_sha256=host.plan_digest(plan))


def test_mcp_initial_plan_and_receipt_require_strict_identity(mcp_initial_backend):
    host, backend, root, state, etc, doc, plan, trust = mcp_initial_backend
    import install_transaction as tx
    tree, inventory = "a"*64, "b"*64
    canonical = {key:doc[key] for key in ("version", "artifact_sha256", "manifest_sha256")}
    canonical.update(signature_verified=True, artifact_integrity_verified=True,
                     publisher_trust_pin_verified=True, installation_authorized=False)
    prepared = {**canonical, **host.prepare.verifier.profile_evidence(doc),
                "canonical":canonical, "status":"PREPARED", "phase":"complete",
                "release_path":str(backend.release), "release_tree_sha256":tree,
                "payload_inventory_sha256":inventory, "installed_distributions":4}
    assert host.validate_mcp_initial_preparation(prepared, doc, plan, release=backend.release,
        tree=tree, payload_digest=inventory) == host.prepare.verifier.profile_evidence(doc)
    for changes in ({"signature_verified":False}, {"artifact_integrity_verified":False},
                    {"publisher_trust_pin_verified":False}, {"installation_authorized":True},
                    {"artifact_sha256":"0"*64}):
        with pytest.raises(tx.RecoveryRequired):
            host.validate_mcp_initial_preparation({**prepared,"canonical":{**canonical,**changes}},
                doc, plan, release=backend.release, tree=tree, payload_digest=inventory)


def test_mcp_initial_execute_rechecks_fresh_plan_and_never_activates_optional(mcp_initial_backend, monkeypatch):
    host, backend, root, state, etc, doc, plan, trust = mcp_initial_backend
    import install_transaction as tx
    monkeypatch.setattr(backend, "_fresh_plan", lambda: {**plan, "https_port": 19443})
    with pytest.raises(tx.RecoveryRequired, match="plan changed"):
        backend.execute(confirm="INSTALL_MCP_CAPABLE_BASE", expected_plan_sha256=host.plan_digest(plan))
    assert not root.exists()
    monkeypatch.setattr(backend, "_fresh_plan", lambda: plan)
    calls = []
    def phases():
        return [tx.Step(name, lambda name=name: calls.append(name) or True, lambda: True)
                for name in tx.PHASES]
    monkeypatch.setattr(backend, "steps", phases)
    assert backend.execute(confirm="INSTALL_MCP_CAPABLE_BASE",
                           expected_plan_sha256=host.plan_digest(plan)) == 0
    assert calls == list(tx.PHASES)
    assert backend.read()["install_plan"] == plan
    assert not backend.units.with_mcp
    assert not etc.exists()
    with pytest.raises(ValueError, match="confirmation"):
        backend.recover(confirm="RECOVER", expected_plan_sha256=host.plan_digest(plan))
    with pytest.raises(tx.RecoveryRequired):
        backend.recover(confirm="RECOVER_MCP_CAPABLE_BASE", expected_plan_sha256=host.plan_digest(plan))
    assert calls == list(tx.PHASES)
