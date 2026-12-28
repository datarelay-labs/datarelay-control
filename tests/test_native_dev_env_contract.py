"""Native development/test environment contracts.

Kept from the former Docker-era runner contracts: the native pieces that still
apply (shared test env defaults, pytest catalog policy, DB driver contract and
operator-facing .env.example guidance).
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_testing_env_defaults_are_loopback_native_ports() -> None:
    text = _read("scripts/testing/_env.sh")
    assert 'GDC_TEST_POSTGRES_HOST_PORT="${GDC_TEST_POSTGRES_HOST_PORT:-55441}"' in text
    assert "GDC_TEST_WIREMOCK_HOST_PORT" in text
    assert 'GDC_TEST_SFTP_HOST_PORT="${GDC_TEST_SFTP_HOST_PORT:-22222}"' in text
    assert 'SOURCE_E2E_SFTP_PORT="${SOURCE_E2E_SFTP_PORT:-$GDC_TEST_SFTP_HOST_PORT}"' in text
    assert "@127.0.0.1:${GDC_TEST_POSTGRES_HOST_PORT}/gdc_pytest" in text
    assert "CONTAINER" not in text


def test_sqlalchemy_keeps_psycopg2_postgresql_url_contract() -> None:
    text = _read("requirements.txt")
    assert "sqlalchemy>=2.0.41,<2.1" in text
    assert "psycopg2-binary" in text


def test_pytest_sessionlocal_targets_allowed_pytest_catalog() -> None:
    """Legacy protection OFF-path loads rules via SessionLocal; must match fixtures."""

    from app.database import DATABASE_URL
    from tests.db_test_policy import ALLOWED_PYTEST_DATABASE_CATALOGS, catalog_name_from_database_url

    catalog = catalog_name_from_database_url(DATABASE_URL)
    assert catalog in ALLOWED_PYTEST_DATABASE_CATALOGS
    assert catalog != "gdc"


def test_env_example_documents_fixed_bootstrap_contract() -> None:
    text = _read(".env.example")
    assert "first install creates admin/admin" in text
    assert "do not\n# generate or persist random administrator passwords" in text
    assert "# GDC_SEED_ADMIN_PASSWORD=" in text
    assert "\nGDC_SEED_ADMIN_PASSWORD=" not in text
    assert "Stellar1!" not in text


def test_env_example_does_not_suggest_wildcard_proxy_peers() -> None:
    text = _read(".env.example")
    assert not re.search(r"^\s*#?\s*GDC_PROXY_FORWARD_TRUSTED_HOSTS=\s*\*", text, re.MULTILINE)
