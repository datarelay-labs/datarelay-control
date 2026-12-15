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



def test_fresh_native_file_bootstrap_and_idempotence(tmp_path):
    import stat
    env = tmp_path / "native.env"
    original = b"# keep comments\nGDC_PLUGINS_DIR=/var/lib/datarelay-control/plugins\n"
    env.write_bytes(original)
    env.chmod(0o640)
    assert bootstrap.bootstrap_native_env(env, existing_install=False)
    data = env.read_bytes()
    assert data.startswith(original)
    values = bootstrap.parse_native_env(data.decode())
    assert re.fullmatch(r"[A-Za-z0-9_-]{64}", values[SALT])
    assert all(len(values[key]) >= 32 for key in bootstrap._SECRET_LENGTHS)
    assert stat.S_IMODE(env.stat().st_mode) == 0o640
    assert not bootstrap.bootstrap_native_env(env, existing_install=False)
    assert env.read_bytes() == data
    assert list(tmp_path.iterdir()) == [env]


def test_existing_native_file_backup_first_preserves_values(tmp_path):
    import stat
    env = tmp_path / "native.env"
    backup = tmp_path / "backups"
    backup.mkdir(mode=0o700)
    original = b"# retained\nSECRET_KEY=existing-value\nGDC_IDENTITY_VAULT_HASH_SALT='legacy-vault'"
    env.write_bytes(original)
    env.chmod(0o600)
    with pytest.raises(ValueError, match="backup directory"):
        bootstrap.bootstrap_native_env(env, existing_install=True)
    assert env.read_bytes() == original
    assert bootstrap.bootstrap_native_env(env, existing_install=True, backup_dir=backup)
    assert env.read_bytes().startswith(original + b"\n")
    values = bootstrap.parse_native_env(env.read_text())
    assert values[SALT] == bootstrap.LEGACY_SALT and values[LEGACY] == "true"
    assert values["SECRET_KEY"] == "existing-value"
    assert values["GDC_IDENTITY_VAULT_HASH_SALT"] == "legacy-vault"
    (saved,) = list(backup.iterdir())
    assert saved.read_bytes() == original and stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert not bootstrap.bootstrap_native_env(env, existing_install=True, backup_dir=backup)
    assert list(backup.iterdir()) == [saved]


@pytest.mark.parametrize("content", [
    "GDC_PROTECTION_HASH_SALT=one\nGDC_PROTECTION_HASH_SALT=two\n",
    "export GDC_PROTECTION_HASH_SALT=value\n",
    "GDC_PROTECTION_HASH_SALT='unterminated\n",
])
def test_ambiguous_native_file_is_unchanged(tmp_path, content):
    env = tmp_path / "native.env"
    env.write_text(content)
    env.chmod(0o600)
    with pytest.raises(ValueError):
        bootstrap.bootstrap_native_env(env, existing_install=False)
    assert env.read_text() == content


def test_insecure_mode_and_symlink_refused(tmp_path):
    env = tmp_path / "native.env"
    env.write_text("# fixture\n")
    env.chmod(0o644)
    with pytest.raises(ValueError, match="private regular file"):
        bootstrap.bootstrap_native_env(env, existing_install=False)
    env.chmod(0o600)
    symlink = tmp_path / "link"
    symlink.symlink_to(env)
    with pytest.raises(OSError):
        bootstrap.bootstrap_native_env(symlink, existing_install=False)
    assert env.read_text() == "# fixture\n"


def test_backup_failure_leaves_existing_env_untouched(tmp_path, monkeypatch):
    env = tmp_path / "native.env"
    env.write_text("# existing\n")
    env.chmod(0o600)
    backup = tmp_path / "backups"
    backup.mkdir(mode=0o700)
    def fail(*args, **kwargs):
        raise OSError("fixture backup write failure")
    monkeypatch.setattr(bootstrap, "_write_private_file", fail)
    with pytest.raises(OSError, match="backup write failure"):
        bootstrap.bootstrap_native_env(env, existing_install=True, backup_dir=backup)
    assert env.read_text() == "# existing\n"
