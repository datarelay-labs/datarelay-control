"""Production secret fail-closed: runtime validation and native installer secret generation."""

from __future__ import annotations

import importlib.util
import secrets
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.production_security import (
    MIN_PRODUCTION_SECRET_LENGTH,
    ProductionSecurityConfigError,
    secret_is_insecure,
    validate_production_security_settings,
)

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "bootstrap_env_secrets_for_security", ROOT / "scripts/release/bootstrap_env_secrets.py"
)
bootstrap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bootstrap)

_STRONG = "A" * MIN_PRODUCTION_SECRET_LENGTH


def _production_ok(**overrides: object) -> SimpleNamespace:
    payload = {
        "APP_ENV": "production",
        "REQUIRE_AUTH": True,
        "AUTH_DEV_HEADER_TRUST": False,
        "JWT_SECRET_KEY": _STRONG,
        "SECRET_KEY": _STRONG.replace("A", "B"),
        "ENCRYPTION_KEY": _STRONG.replace("A", "C"),
        "DATABASE_URL": "postgresql://gdc:strong-production-db-password-ok@127.0.0.1:5432/gdc",
    }
    payload.update(overrides)
    return SimpleNamespace(**payload)


def test_development_defaults_remain_compatible() -> None:
    s = Settings(APP_ENV="development")
    validate_production_security_settings(s)


def test_production_rejects_empty_jwt_secret() -> None:
    with pytest.raises(ProductionSecurityConfigError, match="JWT_SECRET_KEY"):
        validate_production_security_settings(_production_ok(JWT_SECRET_KEY=""))


def test_production_rejects_whitespace_jwt_secret() -> None:
    with pytest.raises(ProductionSecurityConfigError, match="JWT_SECRET_KEY"):
        validate_production_security_settings(_production_ok(JWT_SECRET_KEY="   "))


def test_production_rejects_known_jwt_placeholder() -> None:
    with pytest.raises(ProductionSecurityConfigError, match="JWT_SECRET_KEY"):
        validate_production_security_settings(
            _production_ok(JWT_SECRET_KEY="change-me-in-production")
        )


def test_production_requires_only_runtime_secrets() -> None:
    # No reverse-proxy reload token exists any more; only the runtime secrets are validated.
    validate_production_security_settings(_production_ok())


def test_production_rejects_placeholder_encryption_key() -> None:
    with pytest.raises(ProductionSecurityConfigError, match="ENCRYPTION_KEY"):
        validate_production_security_settings(
            _production_ok(ENCRYPTION_KEY="replace-with-fernet-or-aes-key-placeholder")
        )


def test_production_rejects_default_postgres_password_in_database_url() -> None:
    with pytest.raises(ProductionSecurityConfigError, match="DATABASE_URL password"):
        validate_production_security_settings(
            _production_ok(DATABASE_URL="postgresql://gdc:gdc@127.0.0.1:5432/gdc")
        )


def test_production_rejects_short_secret() -> None:
    with pytest.raises(ProductionSecurityConfigError, match="JWT_SECRET_KEY"):
        validate_production_security_settings(_production_ok(JWT_SECRET_KEY="too-short"))


def test_production_rejects_auth_disabled() -> None:
    with pytest.raises(ProductionSecurityConfigError, match="REQUIRE_AUTH"):
        validate_production_security_settings(_production_ok(REQUIRE_AUTH=False))


def test_production_rejects_dev_header_trust() -> None:
    with pytest.raises(ProductionSecurityConfigError, match="AUTH_DEV_HEADER_TRUST"):
        validate_production_security_settings(_production_ok(AUTH_DEV_HEADER_TRUST=True))


def test_production_accepts_generated_strong_secrets() -> None:
    jwt = secrets.token_urlsafe(48)
    secret = secrets.token_urlsafe(48)
    enc = secrets.token_urlsafe(32)
    pg = secrets.token_urlsafe(24)
    validate_production_security_settings(
        _production_ok(
            JWT_SECRET_KEY=jwt,
            SECRET_KEY=secret,
            ENCRYPTION_KEY=enc,
            DATABASE_URL=f"postgresql://gdc:{pg}@127.0.0.1:5432/gdc",
        )
    )
    for value in (jwt, secret, enc, pg):
        assert secret_is_insecure(value) is None


def test_settings_constructor_fail_closed_in_production() -> None:
    with pytest.raises((ProductionSecurityConfigError, ValidationError)):
        Settings(
            APP_ENV="production",
            JWT_SECRET_KEY="change-me-in-production",
            SECRET_KEY=_STRONG,
            ENCRYPTION_KEY=_STRONG,
            REQUIRE_AUTH=True,
            DATABASE_URL="postgresql://gdc:strong-production-db-password-ok@127.0.0.1:5432/gdc",
        )


def test_settings_constructor_accepts_production_with_strong_secrets() -> None:
    s = Settings(
        APP_ENV="production",
        REQUIRE_AUTH=True,
        AUTH_DEV_HEADER_TRUST=False,
        JWT_SECRET_KEY=_STRONG,
        SECRET_KEY=_STRONG.replace("A", "B"),
        ENCRYPTION_KEY=_STRONG.replace("A", "C"),
        DATABASE_URL="postgresql://gdc:strong-production-db-password-ok@127.0.0.1:5432/gdc",
    )
    assert s.APP_ENV == "production"


def test_prod_alias_is_treated_as_production() -> None:
    with pytest.raises(ProductionSecurityConfigError):
        validate_production_security_settings(_production_ok(APP_ENV="prod", JWT_SECRET_KEY=""))


def test_native_installer_generates_only_runtime_secrets() -> None:
    changes = bootstrap.plan_native_env({}, existing_install=False)
    assert {"SECRET_KEY", "JWT_SECRET_KEY", "ENCRYPTION_KEY"} <= set(changes)
    assert set(changes) <= {
        "SECRET_KEY", "JWT_SECRET_KEY", "ENCRYPTION_KEY", bootstrap.SALT_KEY, bootstrap.LEGACY_KEY,
    }


def test_native_installer_generated_secrets_pass_production_validation() -> None:
    changes = bootstrap.plan_native_env({}, existing_install=False)
    pg = secrets.token_urlsafe(24)
    validate_production_security_settings(
        _production_ok(
            JWT_SECRET_KEY=changes["JWT_SECRET_KEY"],
            SECRET_KEY=changes["SECRET_KEY"],
            ENCRYPTION_KEY=changes["ENCRYPTION_KEY"],
            DATABASE_URL=f"postgresql://gdc:{pg}@127.0.0.1:5432/gdc",
        )
    )
    for key in ("JWT_SECRET_KEY", "SECRET_KEY", "ENCRYPTION_KEY"):
        assert secret_is_insecure(changes[key]) is None


@pytest.mark.parametrize("key", ["JWT_SECRET_KEY", "SECRET_KEY", "ENCRYPTION_KEY"])
def test_native_installer_refuses_known_placeholders_on_fresh_install(key: str) -> None:
    with pytest.raises(ValueError, match=key):
        bootstrap.plan_native_env({key: "change-me-in-production"}, existing_install=False)


def test_existing_secure_env_values_are_not_placeholders() -> None:
    secure = secrets.token_urlsafe(48)
    assert secret_is_insecure(secure) is None
    assert bootstrap.plan_native_env(
        {"JWT_SECRET_KEY": secure}, existing_install=False
    ).get("JWT_SECRET_KEY") is None
