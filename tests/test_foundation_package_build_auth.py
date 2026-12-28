from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_frontend_npmrc_uses_env_token_without_committed_credential() -> None:
    npmrc = _read("frontend/.npmrc")
    assert "${NODE_AUTH_TOKEN}" in npmrc
    assert "ghp_" not in npmrc
    assert "github_pat_" not in npmrc
