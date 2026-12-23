"""Service entrypoints for sensitive detection (M5)."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.orm import Session

from app.sensitive_detection.context import (
    SensitiveDetectionContext,
    build_sensitive_detection_context,
)
from app.sensitive_detection.detection import persist_sensitive_hits, sensitive_detection_enabled
from app.sensitive_detection.operator_workflow import (
    get_sensitive_findings_read_payload,
    normalize_status_filter,
)

logger = logging.getLogger(__name__)


_MISSING = object()


def _dotted_value(event: Any, field_path: str) -> Any:
    """Value at a simple ``$.a.b`` path, or ``_MISSING``. Other path forms count as present."""

    path = field_path.strip()
    if not path.startswith("$."):
        return None
    parts = path[2:].split(".")
    if any(not part or "[" in part or "*" in part for part in parts):
        return None
    current = event
    for part in parts:
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


def _add_declared_findings(
    db: Session,
    ctx: SensitiveDetectionContext,
    *,
    stream_id: int,
    events: list[dict[str, Any]],
) -> None:
    """Add the sensitivity classes that the Stream's own protection rules declare.

    An operator who protects ``$.email_like`` as personal data has said what the field
    is, even when its name is not one the detector recognises. Classification and
    policy rules conditioned on that class must then match too (BFS F-102). These
    findings only feed this batch's downstream stages; they are not persisted as
    detector findings.
    """

    from app.protection.models import StreamProtectionRule

    rows = (
        db.query(StreamProtectionRule.id, StreamProtectionRule.field_path, StreamProtectionRule.sensitivity_class)
        .filter(StreamProtectionRule.stream_id == stream_id, StreamProtectionRule.enabled.is_(True))
        .all()
    )
    if not rows:
        return
    known = {(str(f.get("field_path")), str(f.get("sensitivity_class"))) for f in ctx.findings if isinstance(f, dict)}
    added: list[dict[str, Any]] = []
    for rule_id, field_path, sensitivity_class in rows:
        if not field_path or not sensitivity_class:
            continue
        key = (str(field_path), str(sensitivity_class))
        if key in known:
            continue
        if all(_dotted_value(event, str(field_path)) is _MISSING for event in events):
            continue
        known.add(key)
        added.append(
            {
                "field_path": str(field_path),
                "sensitivity_class": str(sensitivity_class),
                "detection_method": "declared_protection_rule",
                "matched_rule": f"stream_protection_rule:{int(rule_id)}",
            }
        )
    if not added:
        return
    ctx.findings = [*ctx.findings, *added]
    ctx.findings_by_event = {index: list(ctx.findings) for index in range(len(ctx.events))}
    ctx.finding_classes = ctx.finding_classes | {item["sensitivity_class"] for item in added}


def detect_sensitive_fields(
    db: Session,
    *,
    stream_id: int,
    events: list[dict[str, Any]],
    context: SensitiveDetectionContext | None = None,
) -> SensitiveDetectionContext | None:
    """Non-blocking detection on enriched events; logs counts only.

    When ``context`` is supplied, reuses its findings (no re-detection).
    Returns the runtime context for downstream pipeline stages.
    """

    if not events:
        return None
    try:
        ctx = context or build_sensitive_detection_context(stream_id=stream_id, events=events)
        if ctx is None:
            return None
        if not sensitive_detection_enabled():
            return ctx
        counts = persist_sensitive_hits(
            db,
            stream_id=stream_id,
            events=events,
            hits=ctx.findings,
        )
        _add_declared_findings(db, ctx, stream_id=stream_id, events=events)
        logger.info(
            "sensitive_detection stream_id=%s paths_scanned=%s hits=%s upserted=%s passes=%s",
            stream_id,
            counts.get("paths_scanned"),
            counts.get("hits"),
            counts.get("upserted"),
            ctx.detection_passes,
        )
        return ctx
    except Exception:
        logger.exception("sensitive_detection_failed stream_id=%s", stream_id)
        return context


def get_sensitive_findings_for_stream(
    db: Session,
    stream_id: int,
    *,
    status_filter: str | None = None,
) -> dict[str, Any]:
    return get_sensitive_findings_read_payload(
        db,
        stream_id,
        status_filter=normalize_status_filter(status_filter),
    )
