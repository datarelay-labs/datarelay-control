"""Static checks for dev-validation lab templates and native fixture endpoint policy."""

from __future__ import annotations

from pathlib import Path

from app.dev_validation_lab import templates as T
from app.dev_validation_lab.env_defaults import _fixture_endpoint_defaults
from app.runtime.health_scoring_policy import stream_config_excluded_from_health_scoring

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_native_env_defaults_use_loopback_fixture_endpoints() -> None:
    eps = _fixture_endpoint_defaults()
    assert eps["MINIO_ENDPOINT"] == "http://127.0.0.1:59000"
    for key, val in eps.items():
        if key.endswith("_HOST"):
            assert val == "127.0.0.1", key
        if isinstance(val, str):
            assert "-test:" not in val, key


def test_lab_templates_do_not_embed_host_mapped_ports() -> None:
    text = _read("app/dev_validation_lab/templates.py")
    assert "28080" not in text
    assert "18091" not in text
    assert "59000" not in text
    assert "127.0.0.1" not in text


def test_health_scoring_exclusion_flags_remain() -> None:
    assert stream_config_excluded_from_health_scoring({"exclude_from_health_scoring": True}) is True
    assert stream_config_excluded_from_health_scoring(
        {"exclude_from_health_scoring": True, "validation_expected_failure": True}
    ) is True
    assert T.TK_OAUTH_TOKEN_EXCHANGE_FAIL in T.HEALTH_SCORING_EXCLUDED_TEMPLATE_KEYS
    assert "Stream empty-response" in T.LAB_NEGATIVE_PATH_STREAM_TITLES
