"""Dot-path field access for enrichment target fields (``metadata.severity``).

The lookups run in the Rust data plane, which applies the same rules to every
enrichment rule it executes.
"""

from __future__ import annotations

from app.runtime.dataplane import get_field_value, has_field_value, is_valid_field_path

__all__ = ["get_field_value", "has_field_value", "is_valid_field_path"]
