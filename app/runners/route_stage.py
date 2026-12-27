"""M13.2/M13.3 — Route processing pipeline (transform + protection active)."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from app.enrichers.enrichment_engine import apply_enrichments_batch
from app.mappers.mapper import apply_mappings_with_results
from app.classification.engine import classification_enabled
from app.protection.follow import FieldFollower
from app.route_protection.stage import route_protection_stage
from app.route_classification.stage import route_classification_stage
from app.route_policy.stage import route_policy_stage
from app.route_delivery.stage import route_delivery_stage
from app.route_delivery.config import RouteSendOutcome
from app.runners.route_context import (
    RoutePipelineResult,
    RouteProcessingMetrics,
    RouteRuntimeContext,
    RouteStageResult,
    RouteTransformConfig,
    SharedBatchContext,
)
from app.runners.route_transform_config import transform_config_cache_key
from app.runtime.dataplane import copy_transport_metadata, shallow_copy_events
from app.runtime.errors import MappingError


LogFn = Callable[[dict[str, Any]], None]
PreviewFn = Callable[[str, list[dict[str, Any]]], None]
PreviewIssueFn = Callable[[str, str | None, str, str], None]


def _copy_transport_metadata(raw_events: list[dict[str, Any]], transformed: list[dict[str, Any]]) -> None:
    """Carry S3 / DB / remote-file locators and stream dedup registry keys onto transformed events.

    Only keys the transformed event lacks are copied, index by index, and only when the
    batches have the same length (Rust data plane, one call per batch). The dedup keys keep
    ``last_n_hours`` / ``checkpoint_window`` scopes working after route-on delivery.
    """

    copy_transport_metadata(raw_events, transformed)


def _apply_route_transform(
    *,
    stream_id: int,
    route_id: int,
    raw_events: list[dict[str, Any]],
    transform_config: RouteTransformConfig,
    log_fn: LogFn | None = None,
    preview_fn: PreviewFn | None = None,
    preview_issue_fn: PreviewIssueFn | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run existing mapping + enrichment engines for one route."""

    timeline: list[dict[str, Any]] = [{"stage": "transform", "status": "started"}]
    field_mappings = transform_config.field_mappings
    mapping_results = apply_mappings_with_results(raw_events, field_mappings)
    mapped_events: list[dict[str, Any]] = []
    for mapping_result in mapping_results:
        if mapping_result.event_error is not None:
            err = mapping_result.event_error
            if log_fn is not None:
                log_fn(
                    {
                        "stage": "mapping",
                        "stream_id": stream_id,
                        "route_id": route_id,
                        "message": err.error_message,
                        "error_code": err.error_code,
                        **err.to_delivery_log_fields(),
                    }
                )
            raise MappingError(err.error_message)
        mapped_events.append(mapping_result.mapped_event)
        for field_err in mapping_result.field_errors:
            if preview_issue_fn is not None:
                preview_issue_fn("mapping", field_err.rule_id, field_err.output_field, field_err.error_code)
            if log_fn is not None:
                log_fn(
                    {
                        "stage": "mapping",
                        "stream_id": stream_id,
                        "route_id": route_id,
                        "message": field_err.error_message,
                        "status": "FIELD_TRANSFORM_WARNING",
                        **field_err.to_delivery_log_fields(),
                    }
                )

    if preview_fn is not None:
        preview_fn("mapping", mapped_events)
    batch_result = apply_enrichments_batch(
        mapped_events,
        transform_config.enrichment,
        override_policy=transform_config.override_policy,
    )
    enriched_events = batch_result.events
    _copy_transport_metadata(raw_events, enriched_events)
    for field_err in batch_result.field_errors:
        if preview_issue_fn is not None:
            preview_issue_fn("enrichment", field_err.rule_id, field_err.output_field, field_err.error_code)
        if log_fn is not None:
            log_fn(
                {
                    "stage": "enrichment",
                    "stream_id": stream_id,
                    "route_id": route_id,
                    "message": field_err.error_message,
                    "status": "FIELD_TRANSFORM_WARNING",
                    **field_err.to_delivery_log_fields(),
                }
            )

    timeline.append(
        {
            "stage": "transform",
            "status": "completed",
            "mapping_source": transform_config.mapping_source,
            "enrichment_source": transform_config.enrichment_source,
            "fallback_used": transform_config.fallback_used,
            "duration_ms": batch_result.duration_ms,
        }
    )
    return enriched_events, timeline


def _uses_shared_transform(transform_config: RouteTransformConfig | None) -> bool:
    return transform_config is None or (
        transform_config.mapping_source == "stream" and transform_config.enrichment_source == "stream"
    )


def _field_follower(
    shared_batch: SharedBatchContext,
    transform_config: RouteTransformConfig | None,
    events: list[dict[str, Any]],
) -> FieldFollower:
    """Where the Route's Transform put each field; Routes with the same Transform share it."""

    shared = _uses_shared_transform(transform_config)
    cache_key = f"{shared}:{transform_config_cache_key(transform_config) if transform_config is not None else ''}"
    if cache_key not in shared_batch.field_followers:
        shared_batch.field_followers[cache_key] = FieldFollower(
            source_events=shared_batch.extracted_events,
            output_events=events,
            field_mappings=transform_config.field_mappings if transform_config is not None else None,
            enrichment=transform_config.enrichment if transform_config is not None else None,
            shared_events=None if shared else shared_batch.shared_transform_events,
            shared_field_mappings=None if shared else shared_batch.shared_field_mappings,
        )
    return shared_batch.field_followers[cache_key]


def _evaluate_route_drift_policy(
    route_ctx: RouteRuntimeContext,
    shared_batch: SharedBatchContext,
    transform_config: RouteTransformConfig | None,
    events: list[dict[str, Any]],
) -> Any:
    """Drift policy on a Route's own output; None keeps the shared-phase result.

    A Route that inherits the whole shared Transform has the output that the shared phase
    already evaluated. Routes with the same effective override share one evaluation.
    """

    evaluator = shared_batch.route_drift_policy_evaluator
    if evaluator is None or _uses_shared_transform(transform_config) or not events:
        return None
    cache_key = transform_config_cache_key(transform_config)
    if cache_key not in shared_batch.route_drift_policy_cache:
        shared_batch.route_drift_policy_cache[cache_key] = evaluator(
            route_ctx.route_id, transform_config, events, route_ctx.processing_state.field_follower
        )
    return shared_batch.route_drift_policy_cache[cache_key]


def _route_protection_rules_from_ctx(route_ctx: RouteRuntimeContext) -> list[Any]:
    raw = route_ctx.metadata.get("_route_protection_rules")
    return list(raw) if isinstance(raw, list) else []


def _route_classification_rules_from_ctx(route_ctx: RouteRuntimeContext) -> list[Any]:
    raw = route_ctx.metadata.get("_route_classification_rules")
    return list(raw) if isinstance(raw, list) else []


def _route_policy_rules_from_ctx(route_ctx: RouteRuntimeContext) -> list[Any]:
    raw = route_ctx.metadata.get("_route_policy_rules")
    return list(raw) if isinstance(raw, list) else []


def process_route_pipeline(
    route_ctx: RouteRuntimeContext,
    shared_batch: SharedBatchContext,
    *,
    log_fn: LogFn | None = None,
    db: Session | None = None,
    send_fn: Callable[[RouteRuntimeContext, list[dict[str, Any]]], RouteSendOutcome] | None = None,
    run_id: str | None = None,
    preview_only: bool = False,
    preview_fn: PreviewFn | None = None,
    preview_issue_fn: PreviewIssueFn | None = None,
) -> RouteStageResult:
    """Execute per-route pipeline: Transform → Protection → Classification → Policy → Delivery."""

    if preview_only and (send_fn is not None or log_fn is not None):
        raise ValueError("No-write preview cannot have sender or persistence callbacks")
    if (preview_fn is not None or preview_issue_fn is not None) and not preview_only:
        raise ValueError("Preview capture requires explicit no-write preview mode")
    route_ctx.shared_batch_ref = shared_batch
    timeline: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    current_events = list(shared_batch.extracted_events)
    route_ctx.processing_state.current_events = current_events
    if preview_fn is not None:
        preview_fn("input", current_events)

    transform_config = route_ctx.effective_config.transform
    modified = False
    transform_started = time.monotonic()
    if transform_config is not None:
        cache_key = transform_config_cache_key(transform_config)
        cached_events = shared_batch.transform_result_cache.get(cache_key)
        if cached_events is not None:
            # Reuse batch-local transformed events. Downstream protection always
            # copy_event_dict's before mutation, so routes stay isolated.
            current_events = list(cached_events)
            timeline.append({"stage": "transform", "status": "started"})
            timeline.append(
                {
                    "stage": "transform",
                    "status": "completed",
                    "mapping_source": transform_config.mapping_source,
                    "enrichment_source": transform_config.enrichment_source,
                    "fallback_used": transform_config.fallback_used,
                    "reused": True,
                    "duration_ms": 0,
                }
            )
        else:
            current_events, transform_timeline = _apply_route_transform(
                stream_id=route_ctx.stream_id,
                route_id=route_ctx.route_id,
                raw_events=shared_batch.extracted_events,
                transform_config=transform_config,
                log_fn=log_fn,
                **({"preview_fn": preview_fn} if preview_fn is not None else {}),
                **({"preview_issue_fn": preview_issue_fn} if preview_issue_fn is not None else {}),
            )
            shared_batch.transform_result_cache[cache_key] = current_events
            shared_batch.transform_execution_count += 1
            timeline.extend(transform_timeline)
        modified = True
    else:
        timeline.append({"stage": "transform", "status": "skipped", "reason": "no_config"})
        if preview_fn is not None:
            preview_fn("mapping", current_events)

    if preview_fn is not None:
        preview_fn("transform", current_events)
    route_ctx.processing_state.current_events = current_events
    route_ctx.processing_state.field_follower = _field_follower(shared_batch, transform_config, current_events)
    route_ctx.processing_state.schema_drift_policy_result = _evaluate_route_drift_policy(
        route_ctx, shared_batch, transform_config, current_events
    )

    # Preserve pre-protection transform output for checkpoint (mask delivery only).
    checkpoint_events = shallow_copy_events(current_events)

    protection_started = time.monotonic()
    stream_protection_rules = list(shared_batch.shared_runtime_data.get("stream_protection_rules") or [])
    route_overrides = list(shared_batch.shared_runtime_data.get("route_overrides") or [])
    exec_before = shared_batch.protection_execution_count
    protected_events, protection_result, protection_config = route_protection_stage(
        route_ctx,
        shared_batch,
        db=db,
        log_fn=log_fn,
        stream_protection_rules=stream_protection_rules,
        route_protection_rules=_route_protection_rules_from_ctx(route_ctx),
        route_overrides=route_overrides,
        **({"preview_only": True} if preview_only else {}),
    )
    protection_reused = shared_batch.protection_execution_count == exec_before
    protection_duration_ms = (
        0
        if protection_reused
        else max(0, int((time.monotonic() - protection_started) * 1000))
    )
    current_events = protected_events
    if preview_fn is not None:
        preview_fn("protection", current_events)
    route_ctx.processing_state.current_events = current_events
    if protection_result.rules_applied > 0 or protection_result.masked_field_applications > 0:
        modified = True
    timeline.append(
        {
            "stage": "protection",
            "status": "completed",
            "modified": protection_result.masked_field_applications > 0,
            "rules_applied": protection_result.rules_applied,
            "masked_field_applications": protection_result.masked_field_applications,
            "duration_ms": protection_duration_ms,
            "reused": protection_reused,
            "persisted_source": protection_config.resolution.persisted_source,
            "override_count": protection_config.resolution.override_count,
            "ephemeral_rule_count": protection_config.resolution.ephemeral_rule_count,
            "audit_only_count": len(protection_config.audit_only_paths),
        }
    )

    classification_started = time.monotonic()
    stream_classification_rules = list(shared_batch.shared_runtime_data.get("stream_classification_rules") or [])
    classified_events, classification_result, classification_config = route_classification_stage(
        route_ctx,
        shared_batch,
        log_fn=log_fn,
        stream_classification_rules=stream_classification_rules,
        route_classification_rules=_route_classification_rules_from_ctx(route_ctx),
        route_overrides=route_overrides,
    )
    classification_duration_ms = max(0, int((time.monotonic() - classification_started) * 1000))
    current_events = classified_events
    if preview_fn is not None:
        preview_fn("classification", current_events)
    route_ctx.processing_state.current_events = current_events
    if classification_result is not None:
        modified = True
        timeline.append(
            {
                "stage": "classification",
                "status": "completed",
                "classification_level": classification_result.effective_level,
                "matched_rule_count": classification_result.matched_rule_count,
                "persisted_source": classification_result.persisted_source,
                "override_applied": classification_result.override_applied,
                "override_count": classification_config.resolution.override_count,
                "duration_ms": classification_duration_ms,
            }
        )
    else:
        reason = "disabled" if not classification_enabled() else "skipped"
        timeline.append({"stage": "classification", "status": "skipped", "reason": reason})

    policy_started = time.monotonic()
    stream_policy_rules = list(shared_batch.shared_runtime_data.get("stream_policy_rules") or [])
    governance_rules = list(shared_batch.shared_runtime_data.get("governance_rules") or [])
    policy_events, policy_result, _policy_config = route_policy_stage(
        route_ctx,
        shared_batch,
        db=db,
        log_fn=log_fn,
        stream_policy_rules=stream_policy_rules,
        route_policy_rules=_route_policy_rules_from_ctx(route_ctx),
        route_overrides=route_overrides,
        governance_rules=governance_rules,
        **({"preview_only": True} if preview_only else {}),
    )
    policy_duration_ms = max(0, int((time.monotonic() - policy_started) * 1000))
    current_events = policy_events
    if preview_fn is not None:
        preview_fn("policy", current_events)
    route_ctx.processing_state.current_events = current_events
    delivery_allowed = policy_result.delivery_allowed
    timeline.append(
        {
            "stage": "policy",
            "status": "completed",
            "decision": policy_result.decision,
            "policy_action": policy_result.policy_action,
            "decision_reason": policy_result.decision_reason,
            "matched_policy_count": policy_result.matched_policy_count,
            "persisted_source": policy_result.persisted_source,
            "delivery_allowed": delivery_allowed,
            "quarantine_recorded": policy_result.quarantine_recorded,
            "duration_ms": policy_duration_ms,
        }
    )

    route_ctx.processing_state.policy_result = policy_result

    delivery_started = time.monotonic()
    delivery_result = route_delivery_stage(
        route_ctx,
        shared_batch,
        policy_result,
        current_events,
        send_fn=send_fn if delivery_allowed else None,
        log_fn=log_fn,
        run_id=run_id,
        quarantine_event_id=policy_result.quarantine_event_id,
    )
    delivery_duration_ms = max(0, int((time.monotonic() - delivery_started) * 1000))

    if delivery_result.delivery_success is True:
        output_events = current_events
    else:
        output_events = []

    timeline.append(
        {
            "stage": "delivery",
            "status": "completed",
            "delivery_disposition": delivery_result.delivery_disposition,
            "delivery_success": delivery_result.delivery_success,
            "skip_reason": delivery_result.skip_reason,
            "policy_action": delivery_result.policy_action,
            "decision_reason": delivery_result.decision_reason,
            "health_level": delivery_result.health_level,
            "event_count": delivery_result.event_count,
            "duration_ms": delivery_duration_ms,
        }
    )
    route_ctx.processing_state.stage_timeline = timeline
    route_ctx.processing_state.errors = errors

    transform_duration_ms = max(0, int((time.monotonic() - transform_started) * 1000))
    timeline.append({"stage": "transform_timing", "duration_ms": transform_duration_ms})

    return RouteStageResult(
        route_id=route_ctx.route_id,
        events=output_events,
        checkpoint_events=checkpoint_events,
        modified=modified,
        stage_timeline=timeline,
        protection_duration_ms=protection_duration_ms,
        auto_protect_count=len(shared_batch.ephemeral_rules_for(route_ctx)),
        classification_result=classification_result,
        classification_duration_ms=classification_duration_ms,
        policy_result=policy_result,
        policy_duration_ms=policy_duration_ms,
        delivery_allowed=delivery_allowed,
        delivery_result=delivery_result,
        delivery_duration_ms=delivery_duration_ms,
    )


def process_route(
    route_ctx: RouteRuntimeContext,
    shared_batch: SharedBatchContext,
    *,
    log_fn: LogFn | None = None,
    db: Session | None = None,
) -> RouteStageResult:
    """Backward-compatible alias for route pipeline entry."""

    return process_route_pipeline(route_ctx, shared_batch, log_fn=log_fn, db=db)


def process_routes(
    route_contexts: list[RouteRuntimeContext],
    shared_batch: SharedBatchContext,
    *,
    log_fn: LogFn | None = None,
    db: Session | None = None,
    base_metrics: RouteProcessingMetrics | None = None,
    send_fn: Callable[[RouteRuntimeContext, list[dict[str, Any]]], RouteSendOutcome] | None = None,
    run_id: str | None = None,
) -> RoutePipelineResult:
    """Iterate enabled routes through the route pipeline."""

    results: list[RouteStageResult] = []
    transform_count = 0
    transform_duration_ms = 0
    protection_count = 0
    protection_duration_ms = 0
    auto_protect_count = 0
    classification_count = 0
    classification_duration_ms = 0
    classification_override_count = 0
    policy_count = 0
    policy_duration_ms = 0
    policy_allow_count = 0
    policy_audit_count = 0
    policy_block_count = 0
    policy_review_count = 0
    policy_quarantine_count = 0
    delivery_attempt_count = 0
    delivery_success_count = 0
    delivery_failure_count = 0
    delivery_blocked_count = 0
    delivery_review_count = 0
    delivery_quarantine_count = 0
    delivery_duration_ms = 0
    checkpoint_reference: list[dict[str, Any]] = []
    delivery_reference: list[dict[str, Any]] = []

    for route_ctx in route_contexts:
        if not route_ctx.enabled:
            if log_fn is not None:
                log_fn(
                    {
                        "stage": "route_skip",
                        "stream_id": route_ctx.stream_id,
                        "route_id": route_ctx.route_id,
                        "skip_reason": "route_disabled",
                        "message": "route_disabled",
                    }
                )
            continue
        stage_started = time.monotonic()
        stage_result = process_route_pipeline(
            route_ctx,
            shared_batch,
            log_fn=log_fn,
            db=db,
            send_fn=send_fn,
            run_id=run_id,
        )
        results.append(stage_result)
        stage_ms = max(0, int((time.monotonic() - stage_started) * 1000))
        transform_count += 1
        transform_duration_ms += stage_ms
        protection_count += 1
        protection_duration_ms += int(getattr(stage_result, "protection_duration_ms", 0) or 0)
        auto_protect_count += int(getattr(stage_result, "auto_protect_count", 0) or 0)
        cls_result = getattr(stage_result, "classification_result", None)
        if cls_result is not None:
            classification_count += 1
            classification_duration_ms += int(getattr(stage_result, "classification_duration_ms", 0) or 0)
            if bool(getattr(cls_result, "override_applied", False)):
                classification_override_count += 1
        policy_result = getattr(stage_result, "policy_result", None)
        if policy_result is not None:
            policy_count += 1
            policy_duration_ms += int(getattr(stage_result, "policy_duration_ms", 0) or 0)
            decision = str(getattr(policy_result, "decision", "allow"))
            if decision == "allow":
                policy_allow_count += 1
            elif decision == "audit":
                policy_audit_count += 1
            elif decision == "block":
                policy_block_count += 1
            elif decision == "require_review":
                policy_review_count += 1
            elif decision == "quarantine":
                policy_quarantine_count += 1
        delivery_result = getattr(stage_result, "delivery_result", None)
        if delivery_result is not None:
            delivery_attempt_count += 1
            if (
                delivery_result.delivery_disposition == "delivered"
                and delivery_result.delivery_success is True
            ):
                delivery_success_count += 1
            elif (
                delivery_result.delivery_disposition == "delivered"
                and delivery_result.delivery_success is False
            ):
                delivery_failure_count += 1
            elif delivery_result.delivery_disposition == "quarantined":
                delivery_quarantine_count += 1
            elif (
                delivery_result.delivery_disposition == "blocked"
                and delivery_result.policy_action == "require_review"
            ):
                delivery_review_count += 1
            elif delivery_result.delivery_disposition == "blocked":
                delivery_blocked_count += 1
            delivery_duration_ms += int(getattr(stage_result, "delivery_duration_ms", 0) or 0)
            if (
                delivery_result.delivery_disposition == "delivered"
                and delivery_result.delivery_success is True
                and stage_result.events
            ):
                # Checkpoint may need pre-protection fields; delivery must not.
                checkpoint_reference = list(
                    stage_result.checkpoint_events or stage_result.events
                )
                delivery_reference = list(stage_result.events)
        elif stage_result.events and stage_result.delivery_allowed:
            checkpoint_reference = list(
                stage_result.checkpoint_events or stage_result.events
            )
            delivery_reference = list(stage_result.events)

    metrics = RouteProcessingMetrics(
        route_count=base_metrics.route_count if base_metrics else len(route_contexts),
        route_context_build_time_ms=base_metrics.route_context_build_time_ms if base_metrics else 0,
        route_transform_count=transform_count,
        route_transform_duration_ms=transform_duration_ms,
        route_transform_fallback_count=base_metrics.route_transform_fallback_count if base_metrics else 0,
        route_protection_count=protection_count,
        route_protection_duration_ms=protection_duration_ms,
        route_auto_protect_count=auto_protect_count,
        route_classification_count=classification_count,
        route_classification_duration_ms=classification_duration_ms,
        route_classification_override_count=classification_override_count,
        route_policy_count=policy_count,
        route_policy_duration_ms=policy_duration_ms,
        route_policy_allow_count=policy_allow_count,
        route_policy_audit_count=policy_audit_count,
        route_policy_block_count=policy_block_count,
        route_policy_review_count=policy_review_count,
        route_policy_quarantine_count=policy_quarantine_count,
        route_delivery_attempt_count=delivery_attempt_count,
        route_delivery_success_count=delivery_success_count,
        route_delivery_failure_count=delivery_failure_count,
        route_delivery_blocked_count=delivery_blocked_count,
        route_delivery_review_count=delivery_review_count,
        route_delivery_quarantine_count=delivery_quarantine_count,
        route_delivery_duration_ms=delivery_duration_ms,
    )
    return RoutePipelineResult(
        stage_results=results,
        metrics=metrics,
        checkpoint_reference_events=checkpoint_reference,
        delivery_reference_events=delivery_reference,
    )
