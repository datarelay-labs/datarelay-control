"""Mapping engine — JSONPath field extraction only (no enrichment, no formatting).

Pipeline position: EventExtractor → **Mapping** → Enrichment → Formatter → Destination.
"""

from __future__ import annotations

from typing import Any

from app.runtime.dataplane import BasicMapping, copy_json_value, extract_events

from app.mappers.full_event_mapping import (
    FieldTransformRuleResult,
    apply_field_transform_rules,
    apply_full_event_mapping,
    extract_basic_jsonpath_mappings,
    extract_field_transform_rules,
    is_full_event_mapping,
)
from app.mappers.mapping_results import MappingApplyResult, MappingEventError, MappingFieldError
from app.mappers.unmapped_policy import should_pass_through_unmapped
from app.runtime.errors import MappingError


def apply_mapping_with_transform_results(
    event: dict[str, Any],
    field_mappings: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[FieldTransformRuleResult]]:
    """Project one event through the persisted Mapping config and expose per-field advanced evidence."""

    if not isinstance(event, dict):
        raise MappingError(f"apply_mapping expects dict event, got {type(event).__name__}")

    fm = field_mappings or {}
    if not fm:
        return copy_json_value(event), []

    if is_full_event_mapping(fm):
        mapped, errors, _warnings = apply_full_event_mapping(event, fm)
        if errors:
            raise MappingError(errors[0])
        return mapped, []

    mapped = compile_mappings(fm).apply(event)
    rules = extract_field_transform_rules(fm, "transform_rules")
    if not rules:
        return mapped, []

    transformed, results = apply_field_transform_rules(
        event,
        rules,
        initial_output=mapped,
    )
    return transformed, results


def apply_mapping(event: dict[str, Any], field_mappings: dict[str, Any] | None) -> dict[str, Any]:
    """Project ``event`` through basic, full-event, and persisted per-field Mapping rules."""

    mapped, transform_results = apply_mapping_with_transform_results(event, field_mappings)
    first_error = next((result for result in transform_results if not result.success), None)
    if first_error is not None:
        raise MappingError(first_error.error_message or first_error.error_code or "Advanced transform failed")
    return mapped


def apply_mappings(events: list[dict[str, Any]], field_mappings: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Apply :func:`apply_mapping` to each event independently."""

    fm = field_mappings or {}
    if is_full_event_mapping(fm) or extract_field_transform_rules(fm, "transform_rules"):
        return [apply_mapping(event, fm) for event in events]

    return compile_mappings(fm).apply_many(events)


def apply_mappings_with_results(
    events: list[dict[str, Any]],
    field_mappings: dict[str, Any] | None,
) -> list[MappingApplyResult]:
    """Batch mapping with per-event structured errors for runtime delivery_logs.

    Thin compatibility wrapper over :func:`apply_mappings` for StreamRunner.
    Simple JSONPath mappings produce no field-level errors; invalid events yield
    structured ``event_error`` entries instead of aborting the whole batch.
    """

    fm = field_mappings or {}
    if is_full_event_mapping(fm):
        results: list[MappingApplyResult] = []
        for event in events:
            if not isinstance(event, dict):
                results.append(
                    MappingApplyResult(
                        mapped_event={},
                        event_error=MappingEventError(
                            error_code="MAPPING_EVENT_INVALID",
                            error_message=(
                                f"apply_mapping expects dict event, got {type(event).__name__}"
                            ),
                        ),
                    )
                )
                continue
            try:
                mapped, errors, warnings = apply_full_event_mapping(event, fm)
                if errors:
                    results.append(
                        MappingApplyResult(
                            mapped_event={},
                            event_error=MappingEventError(
                                error_code="MAPPING_FAILED",
                                error_message=errors[0],
                            ),
                        )
                    )
                    continue
                field_errors = [
                    MappingFieldError(
                        rule_id=None,
                        output_field="",
                        error_code="MAPPING_FIELD_WARNING",
                        error_message=w,
                    )
                    for w in warnings
                ]
                results.append(MappingApplyResult(mapped_event=mapped, field_errors=field_errors))
            except MappingError as exc:
                results.append(
                    MappingApplyResult(
                        mapped_event={},
                        event_error=MappingEventError(
                            error_code="MAPPING_FAILED",
                            error_message=str(exc),
                        ),
                    )
                )
        return results

    mapping = compile_mappings(fm)
    advanced_rules = extract_field_transform_rules(fm, "transform_rules")
    batch_events = [event for event in events if isinstance(event, dict)]
    batch_mapped = iter(mapping.apply_many(batch_events))
    results = []
    for event in events:
        if not isinstance(event, dict):
            results.append(
                MappingApplyResult(
                    mapped_event={},
                    event_error=MappingEventError(
                        error_code="MAPPING_EVENT_INVALID",
                        error_message=(
                            f"apply_mapping expects dict event, got {type(event).__name__}"
                        ),
                    ),
                )
            )
            continue
        mapped_event = next(batch_mapped)
        transform_results: list[FieldTransformRuleResult] = []
        if advanced_rules:
            mapped_event, transform_results = apply_field_transform_rules(
                event,
                advanced_rules,
                initial_output=mapped_event,
            )
        field_errors = [
            MappingFieldError(
                rule_id=result.rule_id,
                output_field=result.output_field,
                error_code=result.error_code or "ADVANCED_TRANSFORM_FAILED",
                error_message=result.error_message or "Advanced transform failed",
            )
            for result in transform_results
            if not result.success
        ]
        results.append(
            MappingApplyResult(
                mapped_event=mapped_event,
                field_errors=field_errors,
            )
        )
    return results


def compile_mappings(field_mappings: dict[str, Any] | None) -> BasicMapping:
    """Compile the persisted basic JSONPath mappings once for reuse across batches.

    Only plain JSONPath output->path entries take part (meta keys are skipped). The
    unmapped-fields policy of ``field_mappings`` decides whether the unmapped source
    structure is merged into each mapped event.
    """

    return BasicMapping(
        extract_basic_jsonpath_mappings(field_mappings),
        should_pass_through_unmapped(field_mappings),
    )


def build_preview(
    raw_response: Any,
    event_array_path: str | None,
    field_mappings: dict[str, Any],
    enrichment: dict[str, Any],
    override_policy: str = "KEEP_EXISTING",
    event_root_path: str | None = None,
) -> list[dict[str, Any]]:
    """Run extract → map → enrich for UI preview (no I/O, no checkpoint).

    Order:
        ``raw_response`` → :func:`extract_events` → :func:`apply_mappings`
        → :func:`apply_enrichments`.

    This helper does not send data or touch persistence.
    """

    # Local import keeps enrichment module free of mapper imports at load time.
    from app.enrichers.enrichment_engine import apply_enrichments

    extracted = extract_events(raw_response, event_array_path, event_root_path)
    mapped = apply_mappings(extracted, field_mappings)
    return apply_enrichments(mapped, enrichment, override_policy=override_policy)


class Mapper:
    """Thin façade over mapping functions for dependency injection / tests."""

    def apply_mapping(self, event: dict[str, Any], field_mappings: dict[str, str]) -> dict[str, Any]:
        """Delegate to :func:`apply_mapping`."""

        return apply_mapping(event, field_mappings)

    def apply_mappings(self, events: list[dict[str, Any]], field_mappings: dict[str, str]) -> list[dict[str, Any]]:
        """Delegate to :func:`apply_mappings`."""

        return apply_mappings(events, field_mappings)
