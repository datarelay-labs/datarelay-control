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
