"""Shared-phase evaluation of the schema drift policy, the same for a run and for a preview.

Route Processing owns the delivered event of each Route. The shared phase only needs to know what
the shared Transform makes of the batch, so that Auto Protect and the other field policies name the
fields as they are delivered.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from app.protection.follow import FieldFollower
from app.schema_drift_policy import orchestrator
from app.schema_drift_policy.orchestrator import SchemaDriftPolicyResult

logger = logging.getLogger(__name__)


def _get(data: Any, key: str) -> Any:
    return data.get(key) if isinstance(data, dict) else getattr(data, key, None)


def project_shared_transform(runtime_stream: Any, extracted_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The extracted events after the shared Transform (mapping and enrichment)."""

    if not extracted_events:
        return []
    field_mappings = dict(_get(runtime_stream, "field_mappings") or {})
    enrichment = dict(_get(runtime_stream, "enrichment") or {})
    override_policy = str(_get(runtime_stream, "override_policy") or "KEEP_EXISTING")
    if not field_mappings and not enrichment:
        return list(extracted_events)
    try:
        from app.enrichers.enrichment_engine import apply_enrichments_batch
        from app.mappers.mapper import apply_mappings_with_results

        mapping_results = apply_mappings_with_results(extracted_events, field_mappings)
        mapped_events = [
            dict(result.mapped_event) if isinstance(result.mapped_event, dict) else {} for result in mapping_results
        ]
        if not enrichment:
            return mapped_events
        return list(apply_enrichments_batch(mapped_events, enrichment, override_policy=override_policy).events)
    except Exception:
        logger.exception("stream_transform_projection_failed stream_id=%s", _get(runtime_stream, "id"))
        return list(extracted_events)


def evaluate_shared_drift_policy(
    db: Session | None,
    *,
    stream_id: int,
    runtime_stream: Any,
    extracted_events: list[dict[str, Any]],
    shared_events: list[dict[str, Any]],
    detection_context: Any,
    log_fn: Callable[[dict[str, Any]], None] | None = None,
) -> SchemaDriftPolicyResult:
    field_mappings = dict(_get(runtime_stream, "field_mappings") or {})
    enrichment = dict(_get(runtime_stream, "enrichment") or {})
    return orchestrator.apply_schema_drift_policy_to_batch(
        db,
        stream_id=stream_id,
        stream_config_json=dict(_get(runtime_stream, "stream_config") or {}),
        field_mappings=field_mappings,
        enrichment_json=enrichment,
        enriched_events=shared_events,
        detection_context=detection_context,
        log_fn=log_fn,
        follower=FieldFollower(
            source_events=extracted_events,
            output_events=shared_events,
            field_mappings=field_mappings,
            enrichment=enrichment,
        ),
    )


def route_drift_policy_evaluator(
    read: Callable[[Callable[[Session], Any]], Any],
    *,
    stream_id: int,
    runtime_stream: Any,
    detection_context: Any,
    shared_result: SchemaDriftPolicyResult | None,
    log_fn: Callable[[dict[str, Any]], None] | None = None,
) -> Callable[[int, Any, list[dict[str, Any]], FieldFollower], SchemaDriftPolicyResult | None]:
    """Evaluator for the output of Routes that override the shared Transform."""

    def _evaluate(
        route_id: int, transform: Any, events: list[dict[str, Any]], follower: FieldFollower
    ) -> SchemaDriftPolicyResult | None:
        return read(
            lambda db: orchestrator.apply_schema_drift_policy_to_route_output(
                db,
                stream_id=stream_id,
                route_id=route_id,
                stream_config_json=dict(_get(runtime_stream, "stream_config") or {}),
                shared_field_mappings=dict(_get(runtime_stream, "field_mappings") or {}),
                route_field_mappings=transform.field_mappings,
                route_enrichment_json=transform.enrichment,
                route_events=events,
                detection_context=detection_context,
                shared_result=shared_result,
                log_fn=log_fn,
                follower=follower,
            )
        )

    return _evaluate
