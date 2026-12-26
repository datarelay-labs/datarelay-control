"""Record protected delivery payloads when policy quarantine matches."""

from __future__ import annotations

import logging
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import cast, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from app.checkpoints.route_delivery_state import checkpoint_anchor
from app.protection.policy_engine import PolicyBatchResult
from app.quarantine.metrics import (
    QUARANTINE_EVENT_CREATE_FAILED_STAGE,
    QUARANTINE_EVENT_CREATED_STAGE,
    persist_quarantine_observability_log,
)
from app.quarantine.models import (
    QUARANTINE_SOURCE_POLICY,
    QUARANTINE_STATUS_DISCARDED,
    QUARANTINE_STATUS_QUARANTINED,
    StreamQuarantineEvent,
)
from app.quarantine.policy_integration import build_quarantine_reason, matched_quarantine_evaluations

logger = logging.getLogger(__name__)

_MAX_EVENTS = 500


def _snapshot_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in events[:_MAX_EVENTS]:
        if isinstance(item, dict):
            out.append(deepcopy(item))
    return out


def record_policy_quarantine_event(
    db: Session,
    *,
    stream_id: int,
    delivery_events: list[dict[str, Any]],
    policy_result: PolicyBatchResult,
    route_id: int | None = None,
) -> StreamQuarantineEvent | None:
    """Persist quarantine row from protected delivery batch; never stores enriched events."""

    matched = matched_quarantine_evaluations(policy_result)
    if not matched:
        return None

    payload = _snapshot_events(delivery_events)
    if not payload:
        return None

    reason = build_quarantine_reason(policy_result)
    now = datetime.now(timezone.utc)
    metadata = {
        "event_count": len(payload),
        "policy_ids": [int(item.policy_id) for item in matched],
        "policy_names": [str(item.policy_name) for item in matched],
    }
    if route_id is not None:
        metadata["route_id"] = int(route_id)
    row = StreamQuarantineEvent(
        stream_id=int(stream_id),
        route_id=int(route_id) if route_id is not None else None,
        quarantine_reason=reason[:256],
        quarantine_source=QUARANTINE_SOURCE_POLICY,
        status=QUARANTINE_STATUS_QUARANTINED,
        protected_payload_json={"events": payload},
        metadata_json=metadata,
        created_at=now,
        updated_at=now,
    )
    try:
        db.add(row)
        db.flush()
        persist_quarantine_observability_log(
            db,
            stage=QUARANTINE_EVENT_CREATED_STAGE,
            stream_id=int(stream_id),
            quarantine_event_id=int(row.id),
            status=row.status,
            quarantine_reason=reason,
            message="quarantine event created",
            extra={"event_count": len(payload), "quarantine_source": QUARANTINE_SOURCE_POLICY},
        )
        try:
            from app.governance_violations.service import record_quarantine_governance_notifications

            record_quarantine_governance_notifications(db, row)
        except Exception:
            logger.exception("governance_quarantine_notification_failed quarantine_event_id=%s", row.id)
        return row
    except Exception as exc:
        logger.exception("quarantine_event_record_failed stream_id=%s", stream_id)
        try:
            persist_quarantine_observability_log(
                db,
                stage=QUARANTINE_EVENT_CREATE_FAILED_STAGE,
                stream_id=int(stream_id),
                quarantine_event_id=0,
                status=QUARANTINE_STATUS_QUARANTINED,
                quarantine_reason=reason,
                message=str(exc)[:500],
                level="ERROR",
                log_status="FAILED",
                error_code="QUARANTINE_RECORD_FAILED",
            )
        except Exception:
            logger.exception("quarantine_event_create_failed_log_failed stream_id=%s", stream_id)
        return None


def discarded_source_fingerprints(
    db: Session,
    *,
    stream_id: int,
    source_window: str,
) -> dict[int, set[str]]:
    """Source events of the held window whose quarantine an operator discarded, per Route.

    Discard does not move the checkpoint, so a polled source returns the same events again.
    They are resolved for the Route and must not be quarantined a second time (BFS F-1310).
    """

    rows = db.execute(
        select(StreamQuarantineEvent.route_id, StreamQuarantineEvent.metadata_json).where(
            StreamQuarantineEvent.stream_id == int(stream_id),
            StreamQuarantineEvent.route_id.is_not(None),
            StreamQuarantineEvent.status == QUARANTINE_STATUS_DISCARDED,
            cast(StreamQuarantineEvent.metadata_json, JSONB).contains({"source_window": source_window}),
        )
    ).all()
    out: dict[int, set[str]] = {}
    for route_id, meta in rows:
        fingerprints = meta.get("source_fingerprints") if isinstance(meta, dict) else None
        if isinstance(fingerprints, list):
            out.setdefault(int(route_id), set()).update(str(item) for item in fingerprints)
    return out


def _customer_event(event: dict[str, Any]) -> dict[str, Any]:
    """The event without Control's own ``__gdc_*`` keys, which change with Stream settings."""

    return {key: value for key, value in event.items() if not str(key).startswith("__gdc_")}


def _events_not_yet_held(
    db: Session,
    *,
    stream_id: int,
    route_id: int,
    reason: str,
    payload: list[dict[str, Any]],
    fingerprints: list[str],
) -> tuple[StreamQuarantineEvent | None, list[int]]:
    """Positions of the events that no open record of this Route holds in the same protected form.

    A held poll keeps its checkpoint, so events that arrive later come back together with the
    held ones. Holding all of them again let one record deliver what the operator had
    discarded in the other (BFS F-1325). A different reason or protected form is a new decision.
    """

    rows = db.execute(
        select(StreamQuarantineEvent)
        .where(
            StreamQuarantineEvent.stream_id == int(stream_id),
            StreamQuarantineEvent.route_id == int(route_id),
            StreamQuarantineEvent.quarantine_source == QUARANTINE_SOURCE_POLICY,
            StreamQuarantineEvent.status == QUARANTINE_STATUS_QUARANTINED,
            StreamQuarantineEvent.quarantine_reason == reason[:256],
        )
        .order_by(StreamQuarantineEvent.id.desc())
        .limit(100)
        .with_for_update()
    ).scalars().all()
    held: dict[str, list[tuple[dict[str, Any], StreamQuarantineEvent]]] = {}
    for row in rows:
        row_fingerprints = (row.metadata_json or {}).get("source_fingerprints") or []
        row_events = (row.protected_payload_json or {}).get("events") or []
        if len(row_fingerprints) == len(row_events):
            for fingerprint, event in zip(row_fingerprints, row_events):
                held.setdefault(str(fingerprint), []).append((event, row))
    repeated: StreamQuarantineEvent | None = None
    new_indexes: list[int] = []
    for index, fingerprint in enumerate(fingerprints):
        wanted = _customer_event(payload[index])
        match = next((row for event, row in held.get(fingerprint, []) if _customer_event(event) == wanted), None)
        if match is None:
            new_indexes.append(index)
        else:
            repeated = match
    return repeated, new_indexes


def record_route_policy_quarantine_event(
    db: Session,
    *,
    stream_id: int,
    route_id: int,
    destination_id: int,
    delivery_events: list[dict[str, Any]],
    policy_result: PolicyBatchResult,
    decision_reason: str,
    classification_result: Any | None = None,
    override_delivery_behavior: str | None = None,
    drift_quarantine: bool = False,
    backfill_job_id: int | None = None,
    run_id: str | None = None,
    source_window: str | None = None,
    source_batch: str | None = None,
    source_fingerprints: list[str] | None = None,
    review_required: bool = False,
    held_fields: list[dict[str, Any]] | None = None,
) -> StreamQuarantineEvent | None:
    """Route-scoped quarantine; reuse only an open, exact held-window occurrence."""

    matched = matched_quarantine_evaluations(policy_result)
    explicit_override_quarantine = str(override_delivery_behavior or "").strip().lower() == "quarantine"
    if not matched and not drift_quarantine and not explicit_override_quarantine and not review_required:
        return None

    payload = _snapshot_events(delivery_events)
    if not payload:
        return None

    if matched:
        reason = build_quarantine_reason(policy_result)
    elif drift_quarantine:
        reason = f"policy:drift_quarantine:{decision_reason}"[:256]
    elif review_required:
        reason = f"policy:require_review:{decision_reason}"[:256]
    else:
        reason = f"policy:delivery_behavior_quarantine:{decision_reason}"[:256]

    now = datetime.now(timezone.utc)
    cls_level = getattr(classification_result, "effective_level", None) if classification_result else None
    metadata: dict[str, Any] = {
        "event_count": len(payload),
        "route_id": int(route_id),
        "destination_id": int(destination_id),
        "decision_reason": decision_reason,
        "delivery_behavior_override": override_delivery_behavior,
        "classification_level": cls_level,
        "drift_quarantine": drift_quarantine,
    }
    if backfill_job_id is not None:
        metadata["backfill_job_id"] = backfill_job_id
        metadata["run_id"] = run_id
    if matched:
        metadata["policy_ids"] = [int(item.policy_id) for item in matched]
        metadata["policy_names"] = [str(item.policy_name) for item in matched]

    if review_required:
        metadata["review_required"] = True

    if source_window and source_fingerprints and backfill_job_id is None and len(source_fingerprints) == len(delivery_events):
        # What Discard resolves on the next poll of this held window. Only events that are
        # really held: a payload cut at the size limit never marks the rest as discarded.
        metadata["source_window"] = source_window
        metadata["source_fingerprints"] = list(source_fingerprints[: len(payload)])

    # Do not fold pushes, backfills, incomplete snapshots, changed source batches,
    # changed policy decisions or already resolved records into an open quarantine.
    # The runner serializes Stream runs; lock the matched row against resolution.
    if source_window and source_batch and backfill_job_id is None and len(payload) == len(delivery_events):
        metadata["source_window"] = source_window
        metadata["source_batch"] = source_batch
        metadata["protected_batch"] = checkpoint_anchor(payload)
        existing = db.execute(
            select(StreamQuarantineEvent)
            .where(
                StreamQuarantineEvent.stream_id == int(stream_id),
                StreamQuarantineEvent.route_id == int(route_id),
                StreamQuarantineEvent.quarantine_source == QUARANTINE_SOURCE_POLICY,
                StreamQuarantineEvent.status == QUARANTINE_STATUS_QUARANTINED,
                StreamQuarantineEvent.quarantine_reason == reason[:256],
                # Older installations use JSON columns rather than JSONB.
                cast(StreamQuarantineEvent.metadata_json, JSONB).contains(metadata),
            )
            .order_by(StreamQuarantineEvent.id)
            .limit(1)
            .with_for_update()
        ).scalar_one_or_none()
        if existing is not None and existing.protected_payload_json == {"events": payload} and all(
            existing.metadata_json.get(key) == value for key, value in metadata.items()
        ):
            previous = dict(existing.metadata_json or {})
            previous["poll_occurrences"] = int(previous.get("poll_occurrences", 1)) + 1
            existing.metadata_json = previous
            existing.updated_at = now
            db.flush()
            return existing
        metadata["poll_occurrences"] = 1

        fingerprints = list(metadata.get("source_fingerprints") or [])
        if fingerprints:
            repeated_row, new_indexes = _events_not_yet_held(
                db, stream_id=stream_id, route_id=route_id, reason=reason, payload=payload, fingerprints=fingerprints
            )
            if repeated_row is not None and not new_indexes:
                previous = dict(repeated_row.metadata_json or {})
                previous["poll_occurrences"] = int(previous.get("poll_occurrences", 1)) + 1
                repeated_row.metadata_json = previous
                repeated_row.updated_at = now
                db.flush()
                return repeated_row
            if len(new_indexes) < len(payload):
                payload = [payload[index] for index in new_indexes]
                metadata["event_count"] = len(payload)
                metadata["source_fingerprints"] = [fingerprints[index] for index in new_indexes]
                metadata["protected_batch"] = checkpoint_anchor(payload)

    # Added after the lookup so that a held window recorded by an older version still matches.
    if held_fields:
        metadata["held_fields"] = list(held_fields)

    row = StreamQuarantineEvent(
        stream_id=int(stream_id),
        route_id=int(route_id),
        quarantine_reason=reason[:256],
        quarantine_source=QUARANTINE_SOURCE_POLICY,
        status=QUARANTINE_STATUS_QUARANTINED,
        protected_payload_json={"events": payload},
        metadata_json=metadata,
        created_at=now,
        updated_at=now,
    )
    try:
        db.add(row)
        db.flush()
        persist_quarantine_observability_log(
            db,
            stage=QUARANTINE_EVENT_CREATED_STAGE,
            stream_id=int(stream_id),
            quarantine_event_id=int(row.id),
            status=row.status,
            quarantine_reason=reason,
            message="route policy quarantine event created",
            backfill_job_id=backfill_job_id,
            run_id=run_id,
            extra={
                "event_count": len(payload),
                "quarantine_source": QUARANTINE_SOURCE_POLICY,
                "route_id": int(route_id),
            },
        )
        try:
            from app.governance_violations.service import record_quarantine_governance_notifications

            record_quarantine_governance_notifications(db, row)
        except Exception:
            logger.exception("governance_quarantine_notification_failed quarantine_event_id=%s", row.id)
        return row
    except Exception as exc:
        logger.exception("quarantine_event_record_failed stream_id=%s route_id=%s", stream_id, route_id)
        try:
            persist_quarantine_observability_log(
                db,
                stage=QUARANTINE_EVENT_CREATE_FAILED_STAGE,
                stream_id=int(stream_id),
                quarantine_event_id=0,
                status=QUARANTINE_STATUS_QUARANTINED,
                quarantine_reason=reason,
                message=str(exc)[:500],
                level="ERROR",
                log_status="FAILED",
                error_code="QUARANTINE_RECORD_FAILED",
                extra={"route_id": int(route_id)},
                backfill_job_id=backfill_job_id,
                run_id=run_id,
            )
        except Exception:
            logger.exception("quarantine_event_create_failed_log_failed stream_id=%s", stream_id)
        return None
