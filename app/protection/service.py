"""Service entrypoints for protection engine (M6)."""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.protection.engine import ProtectBatchResult, protect_batch
from app.protection.operator_workflow import load_enabled_rules


def protect_events_for_delivery(
    db: Session | None,
    *,
    stream_id: int,
    enriched_events: list[dict[str, Any]],
    ephemeral_rules: list[Any] | None = None,
) -> tuple[list[dict[str, Any]], ProtectBatchResult]:
    """Return outbound delivery copy; enriched input is not mutated."""

    rules = load_enabled_rules(db, stream_id) if db is not None else []
    result = protect_batch(
        enriched_events,
        rules,
        stream_id=stream_id,
        db=db,
        ephemeral_rules=ephemeral_rules,
    )
    return result.events, result


def protect_preview_events(
    db: Session,
    *,
    stream_id: int,
    source_events: list[dict[str, Any]],
    output_events: list[dict[str, Any]],
    field_mappings: dict[str, Any] | None,
    enrichment: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Protect a preview of the shared Transform (saved or not) as a run would protect it."""

    from app.protection.follow import FieldFollower
    from app.route_protection.resolver import (
        follow_protection_config,
        merge_ephemeral_for_route,
        resolve_route_protection_config,
    )
    from app.schema_drift_policy.orchestrator import apply_schema_drift_policy_to_batch
    from app.sensitive_detection.context import build_sensitive_detection_context
    from app.streams.models import Stream

    if not output_events:
        return []
    follower = FieldFollower(
        source_events=source_events,
        output_events=output_events,
        field_mappings=field_mappings,
        enrichment=enrichment,
    )
    stream = db.get(Stream, int(stream_id))
    drift = apply_schema_drift_policy_to_batch(
        db,
        stream_id=stream_id,
        stream_config_json=dict(getattr(stream, "config_json", None) or {}),
        field_mappings=field_mappings,
        enrichment_json=enrichment,
        enriched_events=output_events,
        detection_context=build_sensitive_detection_context(stream_id=stream_id, events=source_events),
        follower=follower,
    )
    config = resolve_route_protection_config(
        route_id=0, stream_id=stream_id, stream_protection_rules=load_enabled_rules(db, stream_id)
    )
    config = follow_protection_config(config, follower)
    result = protect_batch(
        output_events,
        list(config.rules),
        stream_id=stream_id,
        db=db,
        ephemeral_rules=merge_ephemeral_for_route(drift.ephemeral_protection_rules, config),
    )
    return result.events


def commit_identity_vault_after_preview(db: Session | None, stream_id: int) -> None:
    """Commit only when preview/debug created vault rows (tokenization rules enabled)."""

    from app.protection.identity_vault import commit_vault_writes_for_preview

    commit_vault_writes_for_preview(db, stream_id)
