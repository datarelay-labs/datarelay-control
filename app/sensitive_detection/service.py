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


_DECLARABLE_SENSITIVITY_CLASSES = frozenset({"pii", "secret", "security_metadata"})


def _audit_only_governance_declarations(db: Session, stream_id: int) -> list[tuple[str, Any, Any]]:
    """Fields the Stream governs as "Audit only".

    Audit only leaves the value unchanged, so no field protection rule is stored, but the
    operator still declared the field sensitive. Without this the field lost its
    classification and no policy matched, so Audit only audited less than any other action
    (BFS F-303).
    """

    from app.streams.models import Stream

    stream = db.get(Stream, stream_id)
    config = stream.config_json if stream is not None and isinstance(stream.config_json, dict) else {}
    governance = config.get("governance")
    if not isinstance(governance, dict) or not bool(governance.get("enabled", True)):
        return []
    out: list[tuple[str, Any, Any]] = []
    for index, rule in enumerate(governance.get("rules") or []):
        if not isinstance(rule, dict) or not bool(rule.get("enabled", True)):
            continue
        if str(rule.get("default_protection_action") or "audit").strip().lower() != "audit":
            continue
        sensitivity_class = str(rule.get("sensitivity_type") or "").strip().lower()
        if sensitivity_class not in _DECLARABLE_SENSITIVITY_CLASSES:
            continue
        key = rule.get("rule_key") or index
        out.append((f"stream_governance_rule:{key}", rule.get("field_path"), sensitivity_class))
    return out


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

    rows: list[tuple[str, Any, Any]] = [
        (f"stream_protection_rule:{int(rule_id)}", field_path, sensitivity_class)
        for rule_id, field_path, sensitivity_class in (
            db.query(StreamProtectionRule.id, StreamProtectionRule.field_path, StreamProtectionRule.sensitivity_class)
            .filter(StreamProtectionRule.stream_id == stream_id, StreamProtectionRule.enabled.is_(True))
            .all()
        )
    ]
    rows.extend(_audit_only_governance_declarations(db, stream_id))
    if not rows:
        return
    known = {(str(f.get("field_path")), str(f.get("sensitivity_class"))) for f in ctx.findings if isinstance(f, dict)}
    added: list[dict[str, Any]] = []
    for matched_rule, field_path, sensitivity_class in rows:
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
                "matched_rule": matched_rule,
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
    ctx = context or build_sensitive_detection_context(stream_id=stream_id, events=events)
    if ctx is None:
        return None
    try:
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
        # Protection needs the result also when the findings cannot be stored.
        logger.exception("sensitive_detection_failed stream_id=%s", stream_id)
        return ctx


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
