"""Advanced enrichment rule execution (static + calculated/lookup/conditional/normalize).

Rules run in the Rust data plane, one boundary crossing per event batch: static
fields first, then ``__rules`` / ``__computed`` / ``advanced_fields`` in their
persisted order under the override policy. This module keeps the control-plane
side: result dataclasses, structured logging and timing.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from app.mappers.full_event_mapping import FieldTransformRuleResult
from app.runtime.dataplane import enrich_batch, enrich_event, enrich_trace

logger = logging.getLogger(__name__)

_OVERRIDE_KEEP_EXISTING = "KEEP_EXISTING"
_OVERRIDE_FORCE = "OVERRIDE"
_OVERRIDE_ERROR = "ERROR_ON_CONFLICT"


@dataclass
class EnrichmentWarning:
    code: str
    message: str
    rule_type: str | None = None
    target_field: str | None = None

    def to_log_dict(self) -> dict[str, Any]:
        return {
            "stage": "enrichment",
            "code": self.code,
            "message": self.message,
            "rule_type": self.rule_type,
            "target_field": self.target_field,
        }


@dataclass(frozen=True, slots=True)
class EnrichmentFieldError:
    """Field-level enrichment transform failure for runtime delivery_logs."""

    rule_id: str | None
    output_field: str
    error_code: str
    error_message: str
    sample_value: str | None = None

    def to_delivery_log_fields(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "output_field": self.output_field,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "sample_value": self.sample_value,
        }


@dataclass
class EnrichmentBatchResult:
    events: list[dict[str, Any]]
    warnings: list[EnrichmentWarning] = field(default_factory=list)
    field_errors: list[EnrichmentFieldError] = field(default_factory=list)
    duration_ms: int = 0
    warning_count: int = 0


@dataclass
class EnrichmentExecutionResult:
    event: dict[str, Any]
    warnings: list[EnrichmentWarning] = field(default_factory=list)
    field_errors: list[EnrichmentFieldError] = field(default_factory=list)
    transform_results: list[FieldTransformRuleResult] = field(default_factory=list)
    duration_ms: int = 0


@dataclass
class EnrichmentTraceStepResult:
    step_index: int
    rule_type: str
    target_field: str
    executed: bool = True
    blocked: bool = False
    before_present: bool = False
    before_value: Any = None
    after_present: bool = False
    after_value: Any = None
    changed: bool = False
    warnings: list[EnrichmentWarning] = field(default_factory=list)
    error_message: str | None = None


@dataclass
class EnrichmentTraceExecutionResult:
    event: dict[str, Any]
    steps: list[EnrichmentTraceStepResult] = field(default_factory=list)
    duration_ms: int = 0


def _log_warning(warning: EnrichmentWarning) -> None:
    logger.warning("%s", warning.to_log_dict())


def _dedupe_warnings(warnings: list[EnrichmentWarning]) -> list[EnrichmentWarning]:
    seen: set[tuple[str, str | None, str]] = set()
    out: list[EnrichmentWarning] = []
    for w in warnings:
        key = (w.code, w.target_field, w.message)
        if key in seen:
            continue
        seen.add(key)
        out.append(w)
    return out


def _emit_batch_warnings(warnings: list[EnrichmentWarning]) -> None:
    for w in _dedupe_warnings(warnings):
        _log_warning(w)


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def execute_enrichment_trace(
    event: dict[str, Any],
    enrichment: dict[str, Any],
    override_policy: str = _OVERRIDE_KEEP_EXISTING,
    *,
    through_step: int | None = None,
) -> EnrichmentTraceExecutionResult:
    """Trace the existing enrichment engine without changing runtime semantics.

    Runtime order is preserved exactly: top-level static fields first, followed by
    normalized advanced rules. This is a read-only preview/debug helper.
    """

    started = time.monotonic()
    safe_event, raw_steps = enrich_trace(event, enrichment, override_policy, through_step)
    steps = [
        EnrichmentTraceStepResult(
            step_index=step_index,
            rule_type=rule_type,
            target_field=target_field,
            executed=executed,
            blocked=blocked,
            before_present=before_present,
            before_value=before_value,
            after_present=after_present,
            after_value=after_value,
            changed=changed,
            warnings=[EnrichmentWarning(*item) for item in warnings],
            error_message=error_message,
        )
        for (
            step_index,
            rule_type,
            target_field,
            executed,
            blocked,
            before_present,
            before_value,
            after_present,
            after_value,
            changed,
            warnings,
            error_message,
        ) in raw_steps
    ]
    return EnrichmentTraceExecutionResult(event=safe_event, steps=steps, duration_ms=_elapsed_ms(started))


def execute_enrichment(
    event: dict[str, Any],
    enrichment: dict[str, Any],
    override_policy: str = _OVERRIDE_KEEP_EXISTING,
    *,
    emit_logs: bool = True,
) -> EnrichmentExecutionResult:
    """Apply static fields and advanced rules; never inject ``__rules`` into output.

    Raises:
        EnrichmentError: Unknown policy, non-dict event, non JSON-like static value or a
            conflict under ``ERROR_ON_CONFLICT``.
    """

    started = time.monotonic()
    safe_event, raw_warnings, raw_field_errors, raw_results = enrich_event(event, enrichment, override_policy)
    warnings = [EnrichmentWarning(*item) for item in raw_warnings]
    duration_ms = _elapsed_ms(started)
    if emit_logs:
        for w in warnings:
            _log_warning(w)
    return EnrichmentExecutionResult(
        event=safe_event,
        warnings=warnings,
        field_errors=[EnrichmentFieldError(*item) for item in raw_field_errors],
        transform_results=[FieldTransformRuleResult(*item) for item in raw_results],
        duration_ms=duration_ms,
    )


def execute_enrichments(
    events: list[dict[str, Any]],
    enrichment: dict[str, Any],
    override_policy: str = _OVERRIDE_KEEP_EXISTING,
) -> list[dict[str, Any]]:
    """Apply :func:`execute_enrichment` to each event (batch warnings logged once)."""

    return execute_enrichments_batch(events, enrichment, override_policy=override_policy).events


def execute_enrichments_batch(
    events: list[dict[str, Any]],
    enrichment: dict[str, Any],
    override_policy: str = _OVERRIDE_KEEP_EXISTING,
) -> EnrichmentBatchResult:
    """Apply enrichment to a batch; aggregate warnings and emit one log summary."""

    started = time.monotonic()
    if not events:
        return EnrichmentBatchResult(events=[], duration_ms=0)

    out_events, raw_warnings, raw_field_errors = enrich_batch(list(events), enrichment, override_policy)
    deduped = _dedupe_warnings([EnrichmentWarning(*item) for item in raw_warnings])
    _emit_batch_warnings(deduped)
    duration_ms = _elapsed_ms(started)
    if deduped:
        logger.info(
            "%s",
            {
                "stage": "enrichment",
                "message": "enrichment batch completed with warnings",
                "warning_count": len(deduped),
                "duration_ms": duration_ms,
                "event_count": len(out_events),
            },
        )

    return EnrichmentBatchResult(
        events=out_events,
        warnings=deduped,
        field_errors=[EnrichmentFieldError(*item) for item in raw_field_errors],
        duration_ms=duration_ms,
        warning_count=len(deduped),
    )
