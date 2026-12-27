"""Route policy config resolution — dual-read + governance delivery_behavior (M13.5)."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import replace
from typing import Any

from app.protection.models import POLICY_ACTION_AUDIT_ONLY, POLICY_ACTION_QUARANTINE
from app.protection.policy_engine import condition_field_paths
from app.route_policy.config import (
    PersistedSource,
    RoutePolicyConfig,
    RoutePolicyResolution,
    RoutePolicyRuleEntry,
)
from app.route_policy.drift_gates import derive_drift_gates
from app.route_policy.governance_behavior import (
    governed_field_path,
    normalize_delivery_behavior,
    resolve_effective_delivery_behavior,
    route_field_overrides,
)


def _rule_entry_from_row(row: Any, *, source: PersistedSource) -> RoutePolicyRuleEntry:
    return RoutePolicyRuleEntry(
        name=str(getattr(row, "name", "")),
        condition_json=dict(getattr(row, "condition_json", {}) or {}),
        action_type=str(getattr(row, "action_type", "audit_only")),
        enabled=bool(getattr(row, "enabled", True)),
        source=source,  # type: ignore[arg-type]
        id=int(row.id) if getattr(row, "id", None) is not None else None,
    )


def _extract_delivery_behavior(
    route_overrides: list[dict[str, Any]] | None,
    *,
    route_id: int,
    governance_rules: list[dict[str, Any]] | None = None,
    present_paths: Collection[str] | None = None,
) -> str | None:
    """Effective delivery_behavior: route override, else stream default."""

    return resolve_effective_delivery_behavior(
        route_id=route_id,
        route_overrides=route_overrides,
        governance_rules=governance_rules,
        present_paths=present_paths,
    )


def _apply_field_overrides(entry: RoutePolicyRuleEntry, field_overrides: dict[str, str]) -> RoutePolicyRuleEntry:
    """A Route that chose something else than Quarantine for the field only audits the match."""

    if entry.action_type != POLICY_ACTION_QUARANTINE:
        return entry
    chosen = {field_overrides[path] for path in condition_field_paths(entry.condition_json) if path in field_overrides}
    if not chosen or "quarantine" in chosen:
        return entry
    return replace(entry, action_type=POLICY_ACTION_AUDIT_ONLY)


def _blocked_fields(governance_rules: list[dict[str, Any]] | None, field_overrides: dict[str, str]) -> set[str]:
    """Fields whose own Delivery Behavior is Block, unless the Route chose another one."""

    return {
        path
        for rule in governance_rules or []
        if (path := governed_field_path(rule))
        and bool(rule.get("enabled", True))
        and normalize_delivery_behavior(rule.get("default_delivery_behavior")) == "block"
        and field_overrides.get(path, "block") == "block"
    }


def _without_blocked_hold(entry: RoutePolicyRuleEntry, blocked: set[str]) -> RoutePolicyRuleEntry:
    """Block drops the events. Saved Streams also have a holding rule for the field, which would
    keep them releasable on the Quarantine page (F-2828)."""

    if entry.action_type != POLICY_ACTION_QUARANTINE or not (condition_field_paths(entry.condition_json) & blocked):
        return entry
    return replace(entry, action_type=POLICY_ACTION_AUDIT_ONLY)


def _count_delivery_behavior_overrides(
    route_overrides: list[dict[str, Any]] | None,
    *,
    route_id: int,
) -> int:
    count = 0
    for override in route_overrides or []:
        if int(override.get("route_id", -1)) != int(route_id):
            continue
        if not bool(override.get("enabled", True)):
            continue
        if normalize_delivery_behavior(override.get("delivery_behavior")) is not None:
            count += 1
    return count


def resolve_route_policy_config(
    *,
    route_id: int,
    stream_id: int,
    route_policy_rules: list[Any] | None = None,
    stream_policy_rules: list[Any] | None = None,
    route_overrides: list[dict[str, Any]] | None = None,
    governance_rules: list[dict[str, Any]] | None = None,
    schema_drift_policy_result: Any | None = None,
    present_paths: Collection[str] | None = None,
) -> RoutePolicyConfig:
    """Dual-read persisted base; drift gates + delivery_behavior resolved at stage."""

    _ = stream_id
    route_rules = [r for r in (route_policy_rules or []) if bool(getattr(r, "enabled", True))]
    stream_rules = [r for r in (stream_policy_rules or []) if bool(getattr(r, "enabled", True))]

    if route_rules:
        persisted = [_rule_entry_from_row(row, source="route") for row in route_rules]
        persisted_source: PersistedSource = "route"
    elif stream_rules:
        persisted = [_rule_entry_from_row(row, source="stream") for row in stream_rules]
        persisted_source = "stream"
    else:
        persisted = []
        persisted_source = "empty"

    field_overrides = route_field_overrides(route_overrides, route_id=route_id)
    if field_overrides:
        persisted = [_apply_field_overrides(entry, field_overrides) for entry in persisted]
    blocked = _blocked_fields(governance_rules, field_overrides)
    if blocked:
        persisted = [_without_blocked_hold(entry, blocked) for entry in persisted]
    override_delivery_behavior = _extract_delivery_behavior(
        route_overrides,
        route_id=route_id,
        governance_rules=governance_rules,
        present_paths=present_paths,
    )
    drift_review, drift_quarantine = derive_drift_gates(schema_drift_policy_result)

    return RoutePolicyConfig(
        rules=tuple(persisted),
        override_delivery_behavior=override_delivery_behavior,
        resolution=RoutePolicyResolution(
            persisted_source=persisted_source,
            override_count=_count_delivery_behavior_overrides(route_overrides, route_id=route_id),
            fallback_used=persisted_source == "stream",
            drift_review_required=drift_review,
            drift_quarantine_required=drift_quarantine,
        ),
    )
