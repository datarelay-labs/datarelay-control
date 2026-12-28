"""Which governed fields a Route batch contains (BFS F-1802).

A delivery behavior belongs to one field. It must count only when an event has a value there,
and a field that the Transform renamed or that Protection removed is still there for policy.
The Mapping writes ``null`` for a source field that the event does not have, so ``null`` is
not a value (BFS F-1901).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from app.mappers.mapping_rules import normalize_field_mappings
from app.runtime.dataplane import find_values
from app.schema_drift_policy.path_resolve import normalize_protection_json_path

STREAM_FIELD_SOURCES_KEY = "stream_field_sources"


def field_sources(
    *,
    field_mappings: dict[str, Any] | None,
    enrichment_json: dict[str, Any] | None,
) -> dict[str, set[str]]:
    """Output path -> source paths. An enrichment field without a source has an empty set."""

    out: dict[str, set[str]] = {}
    for rule in normalize_field_mappings(field_mappings):
        source = normalize_protection_json_path(rule.source_json_path)
        output = normalize_protection_json_path(rule.output_field)
        if source and output:
            out.setdefault(output, set()).add(source)
    for key, raw in (enrichment_json if isinstance(enrichment_json, dict) else {}).items():
        path = normalize_protection_json_path(str(key))
        if not path:
            continue
        origin = (raw.get("source_field") or raw.get("normalize_source_field")) if isinstance(raw, dict) else None
        if origin:
            out.setdefault(path, set()).add(normalize_protection_json_path(str(origin)))
        else:
            # A plain value is a constant, not a reference: the field is on every event.
            out[path] = set()
    return out


def _has_value(events: Iterable[Any], path: str) -> bool:
    lookup = path.replace("[]", "[*]")  # detection writes array items as ``[]``
    for event in events:
        if not isinstance(event, dict):
            continue
        try:
            values = find_values(event, lookup)
        except Exception:
            return False
        if any(value is not None for value in values):
            return True
    return False


def present_governed_paths(
    paths: Iterable[str],
    *,
    findings: list[dict[str, Any]],
    extracted_events: list[dict[str, Any]],
    route_events: list[dict[str, Any]],
    sources: Iterable[dict[str, set[str]]],
) -> set[str]:
    """The subset of ``paths`` (as given) that this batch contains."""

    # The detector also reports a field whose value is null in every event.
    known = {
        normalize_protection_json_path(str(item.get("field_path")))
        for item in findings
        if isinstance(item, dict) and item.get("inferred_type") != "null"
    }
    source_maps = list(sources)

    def _exists(path: str) -> bool:
        return path in known or _has_value(extracted_events, path) or _has_value(route_events, path)

    out: set[str] = set()
    for raw in paths:
        path = normalize_protection_json_path(raw)
        if not path:
            continue
        if _exists(path):
            out.add(raw)
            continue
        for source_map in source_maps:
            origin = source_map.get(path)
            # An added field has no source that could prove it absent: keep it governed.
            if origin is not None and (not origin or any(_exists(source) for source in origin)):
                out.add(raw)
                break
    return out
