"""Protection mode applicators for single values (M6).

The applicators run in the Rust data plane (``drc-protect``) and are shared
with the batch engine, so a single value is masked exactly like a field in a
protected event batch.
"""

from __future__ import annotations

from typing import Any

from app.runtime.dataplane import full_mask_value, partial_mask_value
from app.runtime.dataplane import hash_mask_value as _native_hash_mask_value


def hash_mask_value(value: Any, *, stream_id: int, hmac_key: bytes) -> Any:
    """``sha256:<hex HMAC>`` for strings; other values use full-mask semantics."""

    _ = stream_id
    return _native_hash_mask_value(value, hmac_key)


__all__ = ["full_mask_value", "hash_mask_value", "partial_mask_value"]
