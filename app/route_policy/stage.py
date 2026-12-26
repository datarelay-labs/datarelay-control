"""Route policy stage — reuses existing Policy Engine with injected rules (M13.5)."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from app.protection.policy_engine import PolicyBatchResult, condition_field_paths, evaluate_injected_policy_batch
from app.quarantine.policy_integration import should_quarantine_batch
from app.quarantine.recording import record_route_policy_quarantine_event
from app.route_policy.config import (
    QUARANTINE_DISCARDED_REASON,
    PolicyDecision,
    RoutePolicyConfig,
    RoutePolicyResult,
)
from app.route_policy.decision import delivery_allowed_for_decision, merge_route_policy_decision
from app.route_policy.field_presence import STREAM_FIELD_SOURCES_KEY, field_sources, present_governed_paths
from app.route_policy.governance_behavior import governed_field_path
from app.route_policy.resolver import resolve_route_policy_config
from app.runners.route_context import RouteRuntimeContext, SharedBatchContext
from app.runners.stream_runner_db import stage_persistence_session
from app.runtime.errors import QuarantinePersistenceError
from app.sensitive_detection.context import findings_from_context


LogFn = Callable[[dict[str, Any]], None]


def _findings_from_shared_batch(shared_batch: SharedBatchContext) -> list[dict[str, Any]]:
    ctx = shared_batch.sensitive_detection_result
    if ctx is None:
        return []
    return findings_from_context(ctx)


def _with_governed_fields(
    route_ctx: RouteRuntimeContext,
    shared_batch: SharedBatchContext,
    *,
    findings: list[dict[str, Any]],
    events: list[dict[str, Any]],
    policy_rules: list[Any],
    governance_entries: list[Any],
) -> tuple[list[dict[str, Any]], set[str]]:
    """Findings plus the fields that policy rules name, and every governed field of the batch."""

    paths = {path for path in map(governed_field_path, governance_entries) if path}
    named: dict[tuple[str, str], str] = {}
    for rule in policy_rules:
        condition = getattr(rule, "condition_json", None)
        for path in condition_field_paths(condition):
            named[(path, str(condition.get("sensitivity_class")))] = str(getattr(rule, "name", ""))
    paths |= {path for path, _ in named}
    if not paths:
        return findings, set()
    transform = route_ctx.effective_config.transform
    present = present_governed_paths(
        paths,
        findings=findings,
        extracted_events=shared_batch.extracted_events,
        route_events=events,
        sources=[
            shared_batch.shared_runtime_data.get(STREAM_FIELD_SOURCES_KEY) or {},
            field_sources(field_mappings=transform.field_mappings, enrichment_json=transform.enrichment)
            if transform is not None
            else {},
        ],
    )
    named_paths = {path for path, _ in named}
    # A finding on a null value must not match a rule that names the field (BFS F-1901).
    kept = [
        item
        for item in findings
        if str(item.get("field_path")) not in named_paths or str(item.get("field_path")) in present
    ]
    known = {(str(item.get("field_path")), str(item.get("sensitivity_class"))) for item in kept}
    declared = [
        {
            "field_path": path,
            "sensitivity_class": sensitivity_class,
            "detection_method": "declared_policy_field",
            "matched_rule": name,
        }
        for (path, sensitivity_class), name in named.items()
        if path in present and (path, sensitivity_class) not in known
    ]
    return [*kept, *declared], present


def _policy_log_stage(decision: PolicyDecision) -> str:
    if decision == "quarantine":
        return "policy_quarantine"
    if decision == "block":
        return "policy_blocked"
    if decision == "require_review":
        return "policy_review_required"
    if decision == "audit":
        return "policy_complete"
    return "policy_complete"


def _drop_discarded_events(
    route_ctx: RouteRuntimeContext,
    shared_batch: SharedBatchContext,
    events: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str] | None]:
    """Leave out events of the held window that an operator already discarded for this Route."""

    data = shared_batch.shared_runtime_data
    fingerprints = data.get("quarantine_source_fingerprints")
    if (
        not data.get("quarantine_source_window")
        or not isinstance(fingerprints, list)
        or len(fingerprints) != len(events)
    ):
        return events, None
    discarded = (data.get("quarantine_discarded_fingerprints") or {}).get(route_ctx.route_id)
    if not discarded:
        return events, list(fingerprints)
    kept = [index for index, item in enumerate(fingerprints) if item not in discarded]
    remaining = [fingerprints[index] for index in kept]
    # Delivery tracking stays aligned with the shorter batch.
    route_ctx.metadata["_delivery_source_fingerprints"] = remaining
    return [events[index] for index in kept], remaining


def route_policy_stage(
    route_ctx: RouteRuntimeContext,
    shared_batch: SharedBatchContext,
    *,
    db: Session | None = None,
    log_fn: LogFn | None = None,
    stream_policy_rules: list[Any] | None = None,
    route_policy_rules: list[Any] | None = None,
    route_overrides: list[dict[str, Any]] | None = None,
    governance_rules: list[dict[str, Any]] | None = None,
    preview_only: bool = False,
) -> tuple[list[dict[str, Any]], RoutePolicyResult, RoutePolicyConfig]:
    """Evaluate policy on post-classification route events; gate delivery per route."""

    input_events = list(route_ctx.processing_state.current_events)
    source_fingerprints: list[str] | None = None
    had_events = bool(input_events)
    if not preview_only:
        input_events, source_fingerprints = _drop_discarded_events(route_ctx, shared_batch, input_events)
    all_discarded = had_events and not input_events
    drift_policy_result = shared_batch.drift_policy_result_for(route_ctx)
    findings, present_paths = _with_governed_fields(
        route_ctx,
        shared_batch,
        findings=_findings_from_shared_batch(shared_batch),
        events=input_events,
        policy_rules=[*(route_policy_rules or []), *(stream_policy_rules or [])],
        governance_entries=[*(route_overrides or []), *(governance_rules or [])],
    )
    config = resolve_route_policy_config(
        route_id=route_ctx.route_id,
        stream_id=route_ctx.stream_id,
        route_policy_rules=route_policy_rules,
        stream_policy_rules=stream_policy_rules,
        route_overrides=route_overrides,
        governance_rules=governance_rules,
        schema_drift_policy_result=drift_policy_result,
        present_paths=present_paths,
    )
    route_ctx.effective_config.policy = config

    started = time.monotonic()
    engine_rules = config.rules_as_engine_types()

    policy_batch_result = PolicyBatchResult(duration_ms=0)
    if input_events and (engine_rules or not config.empty):
        policy_batch_result = evaluate_injected_policy_batch(
            rules=engine_rules,
            events=input_events,
            findings=findings,
        )

    if all_discarded:
        decision, decision_reason = "allow", QUARANTINE_DISCARDED_REASON
    else:
        decision, decision_reason = merge_route_policy_decision(policy_batch_result, config)
    delivery_allowed = delivery_allowed_for_decision(decision)
    quarantine_recorded = False
    quarantine_event_id: int | None = None

    # Require review never sends (spec 096 section 20). Hold the events for the operator: a push
    # cannot be fetched again, and a held poll needs something to release (BFS F-1314).
    review_hold = (
        decision == "require_review"
        and shared_batch.shared_runtime_data.get("run_id") is not None
        and shared_batch.shared_runtime_data.get("backfill_job_id") is None
    )
    # Preview evaluates the same decision but must never persist quarantine records.
    if (decision == "quarantine" or review_hold) and input_events and not preview_only:
        from app.schema_drift_policy.orchestrator import held_new_fields, merge_schema_drift_quarantine

        drift_only = (
            not review_hold
            and not should_quarantine_batch(policy_batch_result)
            and config.resolution.drift_quarantine_required
        )
        if drift_only:
            drift = drift_policy_result
            policy_type = str(getattr(drift, "quarantine_policy_type", None) or "unknown_normal")
            field_paths = [
                str(getattr(item, "enriched_path", "") or "")
                for item in list(getattr(drift, "unknown_fields", []) or [])
                if str(getattr(item, "applied_policy", "") or "") == "quarantine"
            ]
            if not field_paths and drift is not None:
                field_paths = [
                    str(getattr(item, "enriched_path", "") or "")
                    for item in list(getattr(drift, "unknown_fields", []) or [])
                    if getattr(item, "enriched_path", None)
                ]
            policy_batch_result = merge_schema_drift_quarantine(
                policy_batch_result,
                policy_type=policy_type,
                field_paths=[p for p in field_paths if p],
            )
        try:
            with stage_persistence_session(db, required=True) as quarantine_db:
                if quarantine_db is None:  # pragma: no cover - required=True guarantees a session
                    raise QuarantinePersistenceError(route_id=route_ctx.route_id)
                row = record_route_policy_quarantine_event(
                    quarantine_db,
                    stream_id=route_ctx.stream_id,
                    route_id=route_ctx.route_id,
                    destination_id=route_ctx.destination_id,
                    delivery_events=input_events,
                    policy_result=policy_batch_result,
                    decision_reason=decision_reason,
                    classification_result=route_ctx.processing_state.classification_result,
                    override_delivery_behavior=config.override_delivery_behavior,
                    drift_quarantine=drift_only,
                    backfill_job_id=shared_batch.shared_runtime_data.get("backfill_job_id"),
                    run_id=shared_batch.shared_runtime_data.get("run_id"),
                    source_window=shared_batch.shared_runtime_data.get("quarantine_source_window"),
                    source_batch=shared_batch.shared_runtime_data.get("quarantine_source_batch"),
                    source_fingerprints=source_fingerprints,
                    review_required=review_hold,
                    held_fields=held_new_fields(drift_policy_result),
                )
                if row is None:
                    raise QuarantinePersistenceError(route_id=route_ctx.route_id)
                quarantine_recorded = True
                quarantine_event_id = int(row.id)
        except QuarantinePersistenceError:
            raise
        except Exception as exc:
            raise QuarantinePersistenceError(route_id=route_ctx.route_id) from exc

    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    output_events = input_events if delivery_allowed else []

    policy_result = RoutePolicyResult(
        decision=decision,
        matched_policy_count=policy_batch_result.matched_policy_count,
        persisted_source=config.resolution.persisted_source,
        delivery_blocked=not delivery_allowed,
        delivery_allowed=delivery_allowed,
        quarantine_recorded=quarantine_recorded,
        review_required=decision == "require_review",
        override_applied=config.override_delivery_behavior is not None,
        decision_reason=decision_reason,
        policy_action=decision,
        duration_ms=duration_ms,
        policy_batch_result=policy_batch_result,
        quarantine_event_id=quarantine_event_id,
    )
    route_ctx.processing_state.policy_result = policy_result

    if log_fn is not None:
        cls_result = route_ctx.processing_state.classification_result
        log_fn(
            {
                "stage": _policy_log_stage(decision),
                "stream_id": route_ctx.stream_id,
                "route_id": route_ctx.route_id,
                "destination_id": route_ctx.destination_id,
                "decision": decision,
                "policy_action": decision,
                "decision_reason": decision_reason,
                "matched_policy_count": policy_batch_result.matched_policy_count,
                "persisted_source": config.resolution.persisted_source,
                "delivery_behavior_override": config.override_delivery_behavior,
                "drift_review_required": config.resolution.drift_review_required,
                "drift_quarantine_required": config.resolution.drift_quarantine_required,
                "delivery_allowed": delivery_allowed,
                "classification_level": getattr(cls_result, "effective_level", None) if cls_result else None,
                "duration_ms": duration_ms,
                "processing_time_ms": duration_ms,
            }
        )
        from app.protection.policy_metrics import build_policy_evaluation_complete_payload

        policy_batch_result.duration_ms = duration_ms
        if not getattr(policy_batch_result, "policy_count", None):
            policy_batch_result.policy_count = len(engine_rules)
        log_fn(
            build_policy_evaluation_complete_payload(
                stream_id=route_ctx.stream_id,
                route_id=route_ctx.route_id,
                result=policy_batch_result,
            )
        )

    return output_events, policy_result, config
