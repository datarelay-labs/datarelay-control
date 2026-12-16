"""Native packaging contracts, independent of installed services."""
import re
from pathlib import Path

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
