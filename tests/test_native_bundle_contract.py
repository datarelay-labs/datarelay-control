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
