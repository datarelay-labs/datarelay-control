"""Walk extracted event dicts and collect JSONPath-style field paths with inferred types.

The walk runs in the Rust data plane (one call per event or batch). Field paths keep
the legacy spelling: plain ASCII member names use dots (``$.a.b``); any other name is
bracket-quoted (``$['a.b']``) with backslash escapes for backslash, quote and control
characters, so literal punctuation stays distinguishable from nested structure. Arrays
add ``[]`` and sample their first three members.
"""

from __future__ import annotations

from typing import Any

from app.runtime.dataplane import collect_event_field_paths, collect_field_paths

# Coarse types for observation (not drift signals).
TYPE_NULL = "null"
TYPE_BOOLEAN = "boolean"
TYPE_INTEGER = "integer"
TYPE_NUMBER = "number"
TYPE_STRING = "string"
TYPE_OBJECT = "object"
TYPE_ARRAY = "array"
TYPE_MIXED = "mixed"


def merge_inferred_types(existing: str | None, new: str) -> str:
    if not existing or existing == new:
        return new
    if existing == TYPE_MIXED or new == TYPE_MIXED:
        return TYPE_MIXED
    numeric = {TYPE_INTEGER, TYPE_NUMBER}
    if existing in numeric and new in numeric:
        return TYPE_NUMBER
    if {existing, new} <= {TYPE_NULL, existing} or {existing, new} <= {TYPE_NULL, new}:
        return new if existing == TYPE_NULL else existing
    return TYPE_MIXED


def collect_paths_from_event(
    event: Any,
    *,
    max_depth: int,
    max_paths: int,
) -> dict[str, str]:
    """Return path -> inferred type for one extracted event."""

    return collect_event_field_paths(event, max_depth=max_depth, max_paths=max_paths)


def collect_paths_from_events(
    events: list[Any],
    *,
    max_depth: int,
    max_paths: int,
    max_events: int,
) -> dict[str, str]:
    """Merge path inventories from up to ``max_events`` events in one batch."""

    return collect_field_paths(events, max_depth=max_depth, max_paths=max_paths, max_events=max_events)
