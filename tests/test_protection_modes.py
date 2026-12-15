"""M6 protection modes — unit tests."""

from __future__ import annotations

from app.protection.engine import apply_rule_to_event
from app.protection.modes import (
    full_mask_value,
    hash_mask_value,
    partial_mask_value,
)
from app.protection.models import PROTECTION_MODE_FULL_MASK, PROTECTION_MODE_HASH, PROTECTION_MODE_PARTIAL_MASK

_KEY = b"test-salt-key"


def test_full_mask_string() -> None:
    assert full_mask_value("secret-token") == "********"


def test_full_mask_number_and_bool() -> None:
    assert full_mask_value(42) is None
    assert full_mask_value(True) is False


def test_full_mask_object_and_array() -> None:
    assert full_mask_value({"a": 1}) == {}
    assert full_mask_value([1, 2]) == []


def test_partial_mask_email() -> None:
    assert partial_mask_value("alice@example.com") == "a***@e***.com"


def test_partial_mask_phone() -> None:
    assert partial_mask_value("+1-555-123-4567") == "***4567"


def test_partial_mask_generic() -> None:
    assert partial_mask_value("abcdefghij") == "*******ghij"


def test_partial_mask_non_string_fallback() -> None:
    assert partial_mask_value(99) is None


def test_hash_deterministic() -> None:
    a = hash_mask_value("same", stream_id=7, hmac_key=_KEY)
    b = hash_mask_value("same", stream_id=7, hmac_key=_KEY)
    assert a == b
    assert str(a).startswith("sha256:")
    assert len(str(a)) == len("sha256:") + 64


def test_hash_differs_by_value() -> None:
    a = hash_mask_value("a", stream_id=1, hmac_key=_KEY)
    b = hash_mask_value("b", stream_id=1, hmac_key=_KEY)
    assert a != b


class _Rule:
    def __init__(self, field_path: str, protection_mode: str) -> None:
        self.id = 1
        self.stream_id = 1
        self.field_path = field_path
        self.protection_mode = protection_mode
        self.enabled = True


def test_apply_protection_mode_unknown() -> None:
    event = {"x": "secret"}
    applied, warning = apply_rule_to_event(event, _Rule("$.x", "nope"))
    assert applied == 0
    assert warning is not None
    assert "unsupported protection_mode: 'nope'" in warning.error_message
    assert event == {"x": "secret"}
