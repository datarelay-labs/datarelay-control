"""Fresh/legacy planning, including real protection and vault compatibility."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import re

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("bootstrap_env_secrets", ROOT / "scripts/release/bootstrap_env_secrets.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
SALT, LEGACY = bootstrap.SALT_KEY, bootstrap.LEGACY_KEY


def test_fresh_generates_unique_salt_and_retry_preserves_it():
    first = bootstrap.plan_protection_salt({}, existing_install=False)
    second = bootstrap.plan_protection_salt({}, existing_install=False)
    assert re.fullmatch(r"[A-Za-z0-9_-]{64}", first[SALT])
    assert first[SALT] != second[SALT]
    assert bootstrap.plan_protection_salt(first, existing_install=False) == {}


@pytest.mark.parametrize("present", ["", "short", bootstrap.LEGACY_SALT, "x" * 64])
def test_existing_explicit_salt_is_never_rotated(present):
    original = {SALT: present, "GDC_IDENTITY_VAULT_HASH_SALT": "fixture"}
    assert bootstrap.plan_protection_salt(original, existing_install=True) == {}
    assert original[SALT] == present


@pytest.mark.parametrize("weak", ["", "short", bootstrap.LEGACY_SALT, "replace-with-fernet-or-aes-key-placeholder"])
def test_fresh_explicit_weak_salt_is_rejected(weak):
    with pytest.raises(ValueError, match=SALT):
        bootstrap.plan_protection_salt({SALT: weak}, existing_install=False)


def test_fresh_removes_legacy_exception_without_replacing_valid_salt():
    original = {SALT: "x" * 64, LEGACY: "true"}
    assert bootstrap.plan_protection_salt(original, existing_install=False) == {LEGACY: "false"}


def test_legacy_plan_preserves_actual_rust_hmac_and_vault_fingerprint(monkeypatch):
    from app.config import Settings, settings
    from app.protection.engine import apply_rule_to_event, _hmac_key_for_stream
    from app.protection.identity_vault import hash_original_value
    from app.protection.models import PROTECTION_MODE_HASH

    original_salt = Settings.model_fields[SALT].default
    monkeypatch.setattr(settings, SALT, original_salt)
    monkeypatch.setattr(settings, "GDC_IDENTITY_VAULT_HASH_SALT", "")
    rule = SimpleNamespace(id=1, stream_id=12, field_path="$.email", protection_mode=PROTECTION_MODE_HASH)

    def outputs():
        event = {"email": "fixture@example.invalid"}
        count, warning = apply_rule_to_event(event, rule)
        assert count == 1 and warning is None
        fingerprint = hash_original_value(stream_id=12, field_path="$.email", original_value="fixture@example.invalid")
        return _hmac_key_for_stream(12), event["email"], fingerprint

    before = outputs()
    changes = bootstrap.plan_protection_salt({}, existing_install=True)
    assert changes == {SALT: original_salt, LEGACY: "true"}
    monkeypatch.setattr(settings, SALT, changes[SALT])
    assert outputs() == before
    assert bootstrap.plan_protection_salt(changes, existing_install=True) == {}
    monkeypatch.setattr(settings, SALT, bootstrap.plan_protection_salt({}, existing_install=False)[SALT])
    assert all(a != b for a, b in zip(outputs(), before))
