"""Where a protected field is delivered (BFS run 28).

A protection decision names one field. A Transform can rename that field, copy it, or build it
into another value, and each Route can have its own Transform. ``FieldFollower`` answers for one
batch and one Transform: which paths of the delivered event carry this field? Every decision about
a field goes through it (shared rules, Route rules and overrides, Auto Protect, "Audit only" and
false positives), so all of them follow the field in the same way.

Plain mapping rows are followed by their configuration. Everything else (full-event JSONata and
Regex, calculated fields) is followed by value in the Rust data plane, because an expression does
not say which field went where.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from app.mappers.mapping_rules import normalize_field_mappings
from app.runtime.dataplane import trace_fields

_WILDCARD_RE = re.compile(r"\[(?:\*|:|::)\]")
_TRAILING_ITEMS_RE = re.compile(r"(?:\[\])+$")
_INDEX_RE = re.compile(r"\[-?\d+\]")
_QUOTED_NAME_RE = re.compile(r"""\[(['"])([^'".\[\]\\]+)\1\]""")


def canonical_field_path(path: Any) -> str:
    """One spelling per field: ``$.tags[]`` for ``tags[*]`` and for the schema's ``$.tags[][]``."""

    text = str(path or "").strip()
    if not text:
        return ""
    if not text.startswith("$"):
        text = f"$.{text}"
    return _TRAILING_ITEMS_RE.sub("[]", _WILDCARD_RE.sub("[]", text))


def field_key(path: Any) -> str:
    """What two paths have in common when they are the same decision: a list and its items are."""

    text = _QUOTED_NAME_RE.sub(r".\2", canonical_field_path(path))
    return _TRAILING_ITEMS_RE.sub("", _INDEX_RE.sub("[]", text))


def covered_by(path: Any, decided: Iterable[str]) -> bool:
    """True when ``path`` is one of the ``decided`` field keys, or inside one."""

    key = field_key(path)
    return any(_inside(key, name) for name in decided if name and name != "$")


def _inside(path: str, container: str) -> bool:
    return path == container or (path.startswith(container) and path[len(container)] in ".[")


def _related(source: str, origin: str) -> bool:
    if ".." in source or "?" in source or "," in source:
        return True  # not a plain path: it can select any field
    return _inside(source, origin) or _inside(origin, source)


def _rows(field_mappings: dict[str, Any] | None) -> list[tuple[str, str]]:
    """``(source, output)`` of the plain mapping rows. A full-event mode ignores them."""

    mappings = dict(field_mappings or {})
    if str(mappings.get("mapping_mode") or "").startswith("full_event"):
        return []
    return [
        (field_key(rule.source_json_path), canonical_field_path(rule.output_field))
        for rule in normalize_field_mappings(mappings)
    ]


def _computed_outputs(field_mappings: dict[str, Any] | None, enrichment: dict[str, Any] | None) -> set[str]:
    """Fields that an advanced rule or an enrichment rule can write, also over a mapped one."""

    names: list[Any] = []
    for key, value in (enrichment or {}).items():
        names.extend(value if key == "__rules" and isinstance(value, dict) else [key])
    for rule in (field_mappings or {}).get("transform_rules") or []:
        if isinstance(rule, dict):
            names.append(rule.get("output_field"))
    return {field_key(name) for name in names if name}


class FieldFollower:
    """Follows fields through one Transform for one batch."""

    def __init__(
        self,
        *,
        source_events: list[dict[str, Any]],
        output_events: list[dict[str, Any]],
        field_mappings: dict[str, Any] | None,
        enrichment: dict[str, Any] | None,
        shared_events: list[dict[str, Any]] | None = None,
        shared_field_mappings: dict[str, Any] | None = None,
    ) -> None:
        """``shared_events`` is the shared Transform's output, for a Route with its own Transform."""

        self._source_events = source_events
        self._output_events = output_events
        self._shared_events = shared_events or []
        self._unchanged = not field_mappings and not enrichment and not shared_events
        self._rows = _rows(field_mappings)
        self._shared_rows = _rows(shared_field_mappings) if shared_events else self._rows
        self._computed = _computed_outputs(field_mappings, enrichment)
        self._cache: dict[tuple[str, bool], tuple[str, ...]] = {}

    def follow_source(self, paths: Iterable[str]) -> dict[str, tuple[str, ...]]:
        """Delivered paths for fields of the source event (detection, drift)."""

        return self._follow(paths, configured=False)

    def follow_configured(self, paths: Iterable[str]) -> dict[str, tuple[str, ...]]:
        """Delivered paths for fields named in the configuration.

        Such a path is a field of the Route's own output, of the shared Transform's output or of
        the source event: a rule keeps its path when the Transform is changed later.
        """

        return self._follow(paths, configured=True)

    def _follow(self, paths: Iterable[str], *, configured: bool) -> dict[str, tuple[str, ...]]:
        names = {str(path): canonical_field_path(path) for path in paths}
        if self._unchanged:
            return {raw: (path,) if path else () for raw, path in names.items()}
        todo = [path for path in dict.fromkeys(names.values()) if path and (path, configured) not in self._cache]
        if todo:
            self._trace(todo, configured=configured)
        return {raw: self._cache.get((path, configured), ()) for raw, path in names.items()}

    def _trace(self, paths: list[str], *, configured: bool) -> None:
        queries: list[tuple[str, str]] = []
        origins: list[tuple[str, set[str]]] = []
        for path in paths:
            key = field_key(path)
            sources = {
                source for source, output in [*self._shared_rows, *self._rows] if configured and field_key(output) == key
            }
            if configured:
                queries.append(("output", path))
                origins.append((path, sources or {key}))
                if self._shared_events:
                    queries.append(("shared", path))
                    origins.append((path, sources or {key}))
            # A mapping row can give this name to another field; then the source field is not meant.
            if not sources or key in sources:
                queries.append(("source", path))
                origins.append((path, {key}))
        traced = trace_fields(self._source_events, self._shared_events, self._output_events, queries)
        found: dict[str, dict[str, None]] = {path: {} for path in paths}
        for (path, sources), outputs in zip(origins, traced, strict=True):
            for source, output in self._rows:
                for origin in sources:
                    if _inside(origin, source):
                        rest = "[]" if origin == source and path.endswith("[]") else origin[len(source) :]
                        found[path][canonical_field_path(output + rest)] = None
                    elif _inside(source, origin):
                        found[path][output] = None
            for output in outputs:
                delivered = canonical_field_path(output)
                if delivered == path or self._may_carry(delivered, sources):
                    found[path][delivered] = None
        for path, outputs in found.items():
            self._cache[(path, configured)] = tuple(outputs)

    def _may_carry(self, output: str, sources: set[str]) -> bool:
        """False when a plain mapping row fills ``output`` from an unrelated field.

        Two fields can have the same value; only the one that the decision names is meant.
        """

        key = field_key(output)
        if any(_inside(key, name) for name in self._computed):
            return True
        filled_from = [source for source, name in self._rows if _inside(key, field_key(name))]
        return not filled_from or any(_related(source, origin) for source in filled_from for origin in sources)


__all__ = ["FieldFollower", "canonical_field_path", "covered_by", "field_key"]
