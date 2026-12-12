"""Mapping engine — JSONPath field extraction only (no enrichment, no formatting).

Pipeline position: EventExtractor → **Mapping** → Enrichment → Formatter → Destination.
"""

from __future__ import annotations

from typing import Any

from app.runtime.dataplane import (
    BasicMapping,
    copy_json_value,
    extract_events,
    map_batch_full_strict,
    map_batch_full_with_results,
    map_batch_transform_strict,
    map_batch_with_results,
    map_event_with_transforms,
)

from app.mappers.full_event_mapping import (
    FieldTransformRuleResult,
    apply_full_event_mapping,
    extract_basic_jsonpath_mappings,
    extract_field_transform_rules,
    is_full_event_mapping,
)
from app.mappers.mapping_results import MappingApplyResult, MappingEventError, MappingFieldError
from app.mappers.unmapped_policy import should_pass_through_unmapped
from app.runtime.errors import MappingError


def _invalid_event_message(event: Any) -> str:
    return f"apply_mapping expects dict event, got {type(event).__name__}"


def apply_mapping_with_transform_results(
    event: dict[str, Any],
    field_mappings: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[FieldTransformRuleResult]]:
    """Project one event through the persisted Mapping config and expose per-field advanced evidence."""

    if not isinstance(event, dict):
        raise MappingError(_invalid_event_message(event))

    fm = field_mappings or {}
    if not fm:
        return copy_json_value(event), []

    if is_full_event_mapping(fm):
        mapped, errors, _warnings = apply_full_event_mapping(event, fm)
        if errors:
            raise MappingError(errors[0])
        return mapped, []

    mapping = compile_mappings(fm)
    rules = extract_field_transform_rules(fm, "transform_rules")
    mapped, results = map_event_with_transforms(event, mapping, rules)
    return mapped, [FieldTransformRuleResult(*item) for item in results]


def apply_mapping(event: dict[str, Any], field_mappings: dict[str, Any] | None) -> dict[str, Any]:
    """Project ``event`` through basic, full-event, and persisted per-field Mapping rules."""

    mapped, transform_results = apply_mapping_with_transform_results(event, field_mappings)
    first_error = next((result for result in transform_results if not result.success), None)
    if first_error is not None:
        raise MappingError(first_error.error_message or first_error.error_code or "Advanced transform failed")
    return mapped


def apply_mappings(events: list[dict[str, Any]], field_mappings: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Apply :func:`apply_mapping` to each event independently (one data-plane call per batch).

    Raises:
        MappingError: The first event that fails, as :func:`apply_mapping` would.
    """

    fm = field_mappings or {}
    if is_full_event_mapping(fm):
        return map_batch_full_strict(list(events), fm)

    rules = extract_field_transform_rules(fm, "transform_rules")
    if rules:
        batch = list(events)
        if not batch:
            return []
        if not isinstance(batch[0], dict):
            raise MappingError(_invalid_event_message(batch[0]))
        return map_batch_transform_strict(batch, compile_mappings(fm), rules)

    return compile_mappings(fm).apply_many(events)


def _apply_result(item: tuple[Any, Any, list[tuple[Any, ...]]]) -> MappingApplyResult:
    mapped, event_error, field_errors = item
    return MappingApplyResult(
        mapped_event=mapped,
        field_errors=[MappingFieldError(*fields) for fields in field_errors],
        event_error=MappingEventError(*event_error) if event_error is not None else None,
    )


def apply_mappings_with_results(
    events: list[dict[str, Any]],
    field_mappings: dict[str, Any] | None,
) -> list[MappingApplyResult]:
    """Batch mapping with per-event structured errors for runtime delivery_logs.

    Simple JSONPath mappings produce no field-level errors; invalid events yield
    structured ``event_error`` entries instead of aborting the whole batch.
    """

    fm = field_mappings or {}
    if is_full_event_mapping(fm):
        return [_apply_result(item) for item in map_batch_full_with_results(list(events), fm)]

    mapping = compile_mappings(fm)
    advanced_rules = extract_field_transform_rules(fm, "transform_rules")
    return [_apply_result(item) for item in map_batch_with_results(list(events), mapping, advanced_rules)]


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
