"""Governance delivery_behavior normalization (M13.5)."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

_DELIVERY_BEHAVIOR_ALIASES = {
    "continue": "continue",
    "continue_delivery": "continue",
    "allow": "continue",
    "block": "block",
    "quarantine": "quarantine",
    "require_review": "require_review",
    "review": "require_review",
}

# Most restrictive wins when combining route overrides + stream defaults.
_DELIVERY_BEHAVIOR_PRECEDENCE = {
    "quarantine": 4,
    "block": 3,
    "require_review": 2,
    "continue": 1,
}


def normalize_delivery_behavior(raw: Any) -> str | None:
    if raw is None:
        return None
    key = str(raw).strip().lower()
    return _DELIVERY_BEHAVIOR_ALIASES.get(key)


def _pick_most_restrictive(candidates: list[str]) -> str | None:
    best: str | None = None
    best_score = 0
    for item in candidates:
        score = _DELIVERY_BEHAVIOR_PRECEDENCE.get(item, 0)
        if score > best_score:
            best = item
            best_score = score
    return best


def extract_route_override_delivery_behavior(
    route_overrides: list[dict[str, Any]] | None,
    *,
    route_id: int,
) -> str | None:
    """Most restrictive enabled route override delivery_behavior for ``route_id``."""

    candidates: list[str] = []
    for override in route_overrides or []:
        if not isinstance(override, dict):
            continue
        if int(override.get("route_id", -1)) != int(route_id):
            continue
        if not bool(override.get("enabled", True)):
            continue
        normalized = normalize_delivery_behavior(override.get("delivery_behavior"))
        if normalized is not None:
            candidates.append(normalized)
    return _pick_most_restrictive(candidates)


def extract_stream_default_delivery_behavior(
    governance_rules: list[dict[str, Any]] | None,
) -> str | None:
    """Most restrictive enabled stream-rule ``default_delivery_behavior``."""

    candidates: list[str] = []
    for rule in governance_rules or []:
        if not isinstance(rule, dict):
            continue
        if not bool(rule.get("enabled", True)):
            continue
        normalized = normalize_delivery_behavior(rule.get("default_delivery_behavior"))
        if normalized is not None:
            candidates.append(normalized)
    return _pick_most_restrictive(candidates)


def governed_field_path(item: Any) -> str:
    return str(item.get("field_path") or "").strip() if isinstance(item, dict) else ""


def route_field_overrides(
    route_overrides: list[dict[str, Any]] | None,
    *,
    route_id: int,
) -> dict[str, str]:
    """Delivery behavior that ``route_id`` sets for single fields, by field path."""

    out: dict[str, str] = {}
    for override in route_overrides or []:
        path = governed_field_path(override)
        if not path or not bool(override.get("enabled", True)):
            continue
        if int(override.get("route_id", -1)) != int(route_id):
            continue
        behavior = normalize_delivery_behavior(override.get("delivery_behavior"))
        if behavior is not None:
            out[path] = _pick_most_restrictive([behavior, out.get(path, behavior)]) or behavior
    return out


def resolve_effective_delivery_behavior(
    *,
    route_id: int,
    route_overrides: list[dict[str, Any]] | None = None,
    governance_rules: list[dict[str, Any]] | None = None,
    present_paths: Collection[str] | None = None,
) -> str | None:
    """Delivery behavior for one Route: route override, else the stream default.

    ``present_paths`` are the governed fields that the batch contains. With it, an entry
    that names a field counts only when that field is there, and a Route override replaces
    the default of its own field only (BFS F-1802). Entries without a field stay Route-wide.
    Without ``present_paths`` (configuration views) every entry counts.
    """

    if present_paths is None:
        override = extract_route_override_delivery_behavior(route_overrides, route_id=route_id)
        if override is not None:
            return override
        return extract_stream_default_delivery_behavior(governance_rules)

    present = set(present_paths)
    route_wide = [item for item in route_overrides or [] if isinstance(item, dict) and not governed_field_path(item)]
    override = extract_route_override_delivery_behavior(route_wide, route_id=route_id)
    by_field = route_field_overrides(route_overrides, route_id=route_id)
    candidates = [behavior for path, behavior in by_field.items() if path in present]
    if override is not None:
        candidates.append(override)
        return _pick_most_restrictive(candidates)
    default = extract_stream_default_delivery_behavior(
        [
            rule
            for rule in governance_rules or []
            if isinstance(rule, dict)
            and (
                not governed_field_path(rule)
                or (governed_field_path(rule) in present and governed_field_path(rule) not in by_field)
            )
        ]
    )
    if default is not None:
        candidates.append(default)
    return _pick_most_restrictive(candidates)


def has_active_delivery_behavior_gates(
    route_overrides: list[dict[str, Any]] | None = None,
    governance_rules: list[dict[str, Any]] | None = None,
) -> bool:
    """True when any enabled override or stream default carries an explicit delivery_behavior."""

    for override in route_overrides or []:
        if not isinstance(override, dict):
            continue
        if not bool(override.get("enabled", True)):
            continue
        if normalize_delivery_behavior(override.get("delivery_behavior")) is not None:
            return True
    for rule in governance_rules or []:
        if not isinstance(rule, dict):
            continue
        if not bool(rule.get("enabled", True)):
            continue
        if normalize_delivery_behavior(rule.get("default_delivery_behavior")) is not None:
            return True
    return False
