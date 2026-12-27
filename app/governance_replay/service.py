"""Build governance replay feed and operations from existing runtime data (M20.1)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from fastapi import Request

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.governance_policies.models import StreamPolicyAssignment
from app.governance_replay.models import (
    REPLAY_DISPLAY_COMPLETED,
    REPLAY_DISPLAY_DISCARDED,
    REPLAY_DISPLAY_FAILED,
    REPLAY_DISPLAY_PENDING,
    REPLAY_DISPLAY_RUNNING,
    REPLAY_ORIGIN_DELIVERY_FAILURE,
    REPLAY_ORIGIN_QUARANTINE,
    REPLAY_OUTCOME_DISCARDED,
    REPLAY_OUTCOME_FAILURE,
    REPLAY_OUTCOME_SUCCESS,
    REPLAY_WINDOW_24H,
    REPLAY_WINDOW_7D,
    REPLAY_WINDOW_30D,
)
from app.governance_replay.schemas import (
    GovernanceReplayBulkItemResult,
    GovernanceReplayBulkResponse,
    GovernanceReplayDetailResponse,
    GovernanceReplayEntry,
    GovernanceReplayExecuteResponse,
    GovernanceReplayPolicySummary,
    GovernanceReplayQuarantineRef,
    GovernanceReplaySource,
    GovernanceReplayTimelineStep,
    GovernanceReplayViolationRef,
)
from app.governance_violations.service import (
    _derive_violation_status,
    _humanize_quarantine_reason,
    _load_replayed_quarantine_ids,
    _load_stream_names,
    _load_stream_policy_map,
    _resolve_policy_context,
    _violation_id_for_quarantine,
)
from app.quarantine.models import StreamQuarantineEvent
from app.replay.reconciliation import (
    REPLAY_ALREADY_DELIVERED,
    REPLAY_SUPERSEDED,
    failure_occurrences,
    is_superseded,
    reconciliation_info,
)
from app.replay.models import (
    REPLAY_STATUS_DISCARDED,
    REPLAY_STATUS_FAILED,
    REPLAY_STATUS_PENDING,
    REPLAY_STATUS_REPLAYED,
    StreamReplayEvent,
    replay_quarantine_event_id,
)

_DEFAULT_LIMIT = 100
_MAX_LIMIT = 200

_DISPLAY_TO_DB_STATUS = {
    REPLAY_DISPLAY_PENDING: REPLAY_STATUS_PENDING,
    REPLAY_DISPLAY_COMPLETED: REPLAY_STATUS_REPLAYED,
    REPLAY_DISPLAY_FAILED: REPLAY_STATUS_FAILED,
    REPLAY_DISPLAY_DISCARDED: REPLAY_STATUS_DISCARDED,
}


class GovernanceReplayNotFoundError(Exception):
    def __init__(self, replay_id: int) -> None:
        self.replay_id = replay_id
        super().__init__(f"governance replay event not found: {replay_id}")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _notify_replay_governance_events(
    db: Session,
    *,
    replay_id: int,
    outcome: str,
    retry_count_before: int,
    message: str | None = None,
) -> None:
    from app.governance_notifications.models import (
        EVENT_REPLAY_COMPLETED,
        EVENT_REPLAY_FAILED,
        EVENT_REPLAY_RETRIED,
    )
    from app.governance_notifications.service import NotificationService

    payload = {
        "replay_event_id": int(replay_id),
        "outcome": outcome,
        "message": message,
    }
    if int(retry_count_before) > 0:
        NotificationService.record_event(
            db,
            event_type=EVENT_REPLAY_RETRIED,
            severity="INFO",
            payload=payload,
        )
    if outcome in {"replayed", "completed"}:
        NotificationService.record_event(
            db,
            event_type=EVENT_REPLAY_COMPLETED,
            severity="INFO",
            payload=payload,
        )
    elif outcome == "failed":
        NotificationService.record_event(
            db,
            event_type=EVENT_REPLAY_FAILED,
            severity="HIGH",
            payload=payload,
        )
    NotificationService.dispatch_pending(db)


def _window_bounds(window: str, *, until: datetime | None = None) -> tuple[datetime, datetime]:
    end = until or _utc_now()
    if window == REPLAY_WINDOW_7D:
        return end - timedelta(days=7), end
    if window == REPLAY_WINDOW_30D:
        return end - timedelta(days=30), end
    return end - timedelta(hours=24), end


def _to_display_status(row: StreamReplayEvent) -> str:
    raw = str(row.status or "")
    if raw == REPLAY_STATUS_PENDING:
        if row.last_replay_at is not None and row.retry_count > 0:
            return REPLAY_DISPLAY_RUNNING
        return REPLAY_DISPLAY_PENDING
    if raw == REPLAY_STATUS_REPLAYED:
        return REPLAY_DISPLAY_COMPLETED
    if raw == REPLAY_STATUS_FAILED:
        return REPLAY_DISPLAY_FAILED
    if raw == REPLAY_STATUS_DISCARDED:
        return REPLAY_DISPLAY_DISCARDED
    return REPLAY_DISPLAY_PENDING


def _outcome_for_row(row: StreamReplayEvent) -> str | None:
    raw = str(row.status or "")
    if raw == REPLAY_STATUS_REPLAYED:
        return REPLAY_OUTCOME_SUCCESS
    if raw == REPLAY_STATUS_FAILED:
        return REPLAY_OUTCOME_FAILURE
    if raw == REPLAY_STATUS_DISCARDED:
        return REPLAY_OUTCOME_DISCARDED
    return None


def _status_note(row: StreamReplayEvent) -> str | None:
    if str(row.status or "") == REPLAY_STATUS_DISCARDED and is_superseded(row):
        info = reconciliation_info(row) or {}
        return str(info.get("message") or "Superseded: these events were already delivered.")
    return None


def _completed_at(row: StreamReplayEvent) -> datetime | None:
    raw = str(row.status or "")
    if raw in {REPLAY_STATUS_REPLAYED, REPLAY_STATUS_FAILED, REPLAY_STATUS_DISCARDED}:
        return row.last_replay_at or row.updated_at
    return None


def _find_quarantine_for_replay(db: Session, row: StreamReplayEvent) -> StreamQuarantineEvent | None:
    mapping = _load_quarantine_for_replays(db, [row])
    return mapping.get(int(row.id))


def _load_quarantine_for_replays(
    db: Session,
    rows: list[StreamReplayEvent],
) -> dict[int, StreamQuarantineEvent | None]:
    """Resolve only explicitly persisted quarantine provenance.

    Replay rows without an explicit quarantine origin are delivery-failure
    recovery events, even when the same Stream has older quarantine history.
    """

    if not rows:
        return {}

    quarantine_ids = {
        quarantine_id
        for row in rows
        if (quarantine_id := replay_quarantine_event_id(row)) is not None
    }
    quarantine_by_id: dict[int, StreamQuarantineEvent] = {}
    if quarantine_ids:
        quarantine_by_id = {
            int(row.id): row
            for row in db.execute(
                select(StreamQuarantineEvent).where(StreamQuarantineEvent.id.in_(quarantine_ids))
            ).scalars()
        }

    out: dict[int, StreamQuarantineEvent | None] = {}
    for row in rows:
        quarantine_id = replay_quarantine_event_id(row)
        quarantine = quarantine_by_id.get(int(quarantine_id)) if quarantine_id is not None else None
        if quarantine is not None and int(quarantine.stream_id) != int(row.stream_id):
            quarantine = None
        out[int(row.id)] = quarantine
    return out


def _correlation_id_from_quarantine(quarantine: StreamQuarantineEvent | None) -> str | None:
    if quarantine is None:
        return None
    return _violation_id_for_quarantine(int(quarantine.id))


def _replay_origin_from_quarantine(quarantine: StreamQuarantineEvent | None) -> str:
    if quarantine is not None:
        return REPLAY_ORIGIN_QUARANTINE
    return REPLAY_ORIGIN_DELIVERY_FAILURE


def _correlation_id_for_replay(
    db: Session,
    row: StreamReplayEvent,
    *,
    quarantine: StreamQuarantineEvent | None = None,
) -> str | None:
    if quarantine is None:
        quarantine = _find_quarantine_for_replay(db, row)
    correlated = _correlation_id_from_quarantine(quarantine)
    if correlated is not None:
        return correlated
    return f"r-{int(row.id)}"


def _replay_origin(
    db: Session,
    row: StreamReplayEvent,
    *,
    quarantine: StreamQuarantineEvent | None = None,
) -> str:
    if quarantine is None:
        quarantine = _find_quarantine_for_replay(db, row)
    return _replay_origin_from_quarantine(quarantine)


def _stream_ids_for_policy(db: Session, policy_id: int) -> list[int]:
    rows = list(
        db.execute(
            select(StreamPolicyAssignment.stream_id).where(
                StreamPolicyAssignment.policy_id == int(policy_id),
                StreamPolicyAssignment.enabled.is_(True),
            )
        ).scalars()
    )
    return [int(sid) for sid in rows]


def _held_policy_names(quarantine: StreamQuarantineEvent | None) -> list[str]:
    """Names stored with the hold; a failed delivery was not caused by a policy."""

    meta = quarantine.metadata_json if quarantine is not None else None
    return [str(name) for name in (meta.get("policy_names") or []) if name] if isinstance(meta, dict) else []


def _row_to_entry(
    db: Session,
    row: StreamReplayEvent,
    *,
    stream_names: dict[int, str],
    stream_policies: dict[int, list],
    quarantine: StreamQuarantineEvent | None = None,
) -> GovernanceReplayEntry:
    ctx = _resolve_policy_context(
        db,
        stream_id=int(row.stream_id),
        stream_policies=stream_policies,
        runtime_policy_names=_held_policy_names(quarantine),
        held_at=quarantine.created_at if quarantine is not None else None,
    )
    return GovernanceReplayEntry(
        id=int(row.id),
        policy_id=ctx.policy_id,
        policy_name=ctx.policy_name,
        stream_id=int(row.stream_id),
        stream_name=stream_names.get(int(row.stream_id), f"Stream {row.stream_id}"),
        status=_to_display_status(row),
        created_at=row.created_at,
        completed_at=_completed_at(row),
        outcome=_outcome_for_row(row),
        event_count=int(row.event_count or 0),
        correlation_id=_correlation_id_for_replay(db, row, quarantine=quarantine),
        route_id=int(row.route_id) if row.route_id is not None else None,
        destination_id=int(row.destination_id),
        occurrence_count=failure_occurrences(row),
        status_note=_status_note(row),
    )


def _matches_display_status(row: StreamReplayEvent, display_status: str) -> bool:
    current = _to_display_status(row)
    if display_status == REPLAY_DISPLAY_RUNNING:
        return current == REPLAY_DISPLAY_RUNNING
    if display_status == REPLAY_DISPLAY_PENDING:
        return current == REPLAY_DISPLAY_PENDING
    return current == display_status


def list_governance_replay_events(
    db: Session,
    *,
    window: str = REPLAY_WINDOW_24H,
    policy_id: int | None = None,
    stream_id: int | None = None,
    status: str | None = None,
    limit: int = _DEFAULT_LIMIT,
) -> tuple[list[GovernanceReplayEntry], int, int, int]:
    since, until = _window_bounds(window)
    lim = max(1, min(int(limit), _MAX_LIMIT))

    stmt = (
        select(StreamReplayEvent)
        .where(
            StreamReplayEvent.created_at >= since,
            StreamReplayEvent.created_at < until,
        )
        .order_by(StreamReplayEvent.created_at.desc(), StreamReplayEvent.id.desc())
    )

    if stream_id is not None:
        stmt = stmt.where(StreamReplayEvent.stream_id == int(stream_id))

    if policy_id is not None:
        policy_stream_ids = _stream_ids_for_policy(db, int(policy_id))
        if not policy_stream_ids:
            return [], 0, 0, 0
        stmt = stmt.where(StreamReplayEvent.stream_id.in_(policy_stream_ids))

    if status is not None and status != REPLAY_DISPLAY_RUNNING:
        db_status = _DISPLAY_TO_DB_STATUS.get(str(status))
        if db_status is not None:
            stmt = stmt.where(StreamReplayEvent.status == db_status)

    rows = list(db.execute(stmt.limit(lim * 3)).scalars())
    if not rows:
        return [], 0, 0, 0

    stream_ids = {int(r.stream_id) for r in rows}
    stream_names = _load_stream_names(db, stream_ids)
    stream_policies = _load_stream_policy_map(db, stream_ids)
    quarantine_by_replay_id = _load_quarantine_for_replays(db, rows)

    entries: list[GovernanceReplayEntry] = []
    queue_count = 0
    failed_count = 0
    recent_count = 0

    for row in rows:
        if status is not None and not _matches_display_status(row, str(status)):
            continue
        entry = _row_to_entry(
            db,
            row,
            stream_names=stream_names,
            stream_policies=stream_policies,
            quarantine=quarantine_by_replay_id.get(int(row.id)),
        )
        entries.append(entry)
        disp = entry.status
        if disp in {REPLAY_DISPLAY_PENDING, REPLAY_DISPLAY_RUNNING}:
            queue_count += 1
        elif disp == REPLAY_DISPLAY_FAILED:
            failed_count += 1
        elif disp == REPLAY_DISPLAY_COMPLETED:
            recent_count += 1
        if len(entries) >= lim:
            break

    return entries, queue_count, failed_count, recent_count


def get_governance_replay_detail(
    db: Session,
    replay_id: int,
    *,
    window: str = REPLAY_WINDOW_30D,
) -> GovernanceReplayDetailResponse:
    row = db.get(StreamReplayEvent, int(replay_id))
    if row is None:
        raise GovernanceReplayNotFoundError(replay_id)

    stream_ids = {int(row.stream_id)}
    stream_names = _load_stream_names(db, stream_ids)
    stream_policies = _load_stream_policy_map(db, stream_ids)

    quarantine_map = _load_quarantine_for_replays(db, [row])
    quarantine = quarantine_map.get(int(row.id))

    entry = _row_to_entry(
        db,
        row,
        stream_names=stream_names,
        stream_policies=stream_policies,
        quarantine=quarantine,
    )
    ctx = _resolve_policy_context(
        db,
        stream_id=int(row.stream_id),
        stream_policies=stream_policies,
        runtime_policy_names=_held_policy_names(quarantine),
        held_at=quarantine.created_at if quarantine is not None else None,
    )
    policy_summary = GovernanceReplayPolicySummary(
        policy_id=ctx.policy_id,
        policy_name=ctx.policy_name,
        policy_status=ctx.policy_status,
        policy_version=ctx.policy_version,
    )

    violation_ref: GovernanceReplayViolationRef | None = None
    quarantine_ref: GovernanceReplayQuarantineRef | None = None
    if quarantine is not None:
        violation_status = _derive_violation_status(
            quarantine_status=str(quarantine.status),
            quarantine_event_id=int(quarantine.id),
            replayed_quarantine_ids=_load_replayed_quarantine_ids(
                db, stream_ids=stream_ids, quarantine_event_ids={int(quarantine.id)}
            ),
        )
        reason = _humanize_quarantine_reason(
            str(quarantine.quarantine_reason),
            quarantine_source=str(quarantine.quarantine_source),
        )
        violation_id = _violation_id_for_quarantine(int(quarantine.id))
        violation_ref = GovernanceReplayViolationRef(
            violation_id=violation_id,
            status=violation_status,
            reason=reason,
        )
        quarantine_ref = GovernanceReplayQuarantineRef(
            quarantine_event_id=int(quarantine.id),
            status=str(quarantine.status),
            quarantine_reason=str(quarantine.quarantine_reason),
            created_at=quarantine.created_at,
        )

    source = GovernanceReplaySource(
        origin=_replay_origin_from_quarantine(quarantine),
        violation=violation_ref,
        quarantine=quarantine_ref,
    )

    timeline: list[GovernanceReplayTimelineStep] = [
        GovernanceReplayTimelineStep(
            step="replay_created",
            label="Replay created",
            event_time=row.created_at,
        ),
    ]
    if row.last_replay_at is not None or int(row.retry_count or 0) > 0:
        timeline.append(
            GovernanceReplayTimelineStep(
                step="replay_started",
                label="Replay started",
                event_time=row.last_replay_at or row.updated_at,
            )
        )
    if str(row.status) == REPLAY_STATUS_REPLAYED:
        timeline.append(
            GovernanceReplayTimelineStep(
                step="replay_completed",
                label="Replay completed",
                event_time=row.last_replay_at or row.updated_at,
            )
        )
    elif str(row.status) == REPLAY_STATUS_FAILED:
        timeline.append(
            GovernanceReplayTimelineStep(
                step="replay_failed",
                label="Replay failed",
                event_time=row.updated_at or row.last_replay_at,
            )
        )
    elif str(row.status) == REPLAY_STATUS_DISCARDED:
        timeline.append(
            GovernanceReplayTimelineStep(
                step="replay_discarded",
                label="Replay discarded",
                event_time=row.updated_at,
            )
        )

    can_execute = str(row.status) in {REPLAY_STATUS_PENDING, REPLAY_STATUS_FAILED}
    # Same state machine as execute: only open jobs; replaying/replayed/discarded are final or owned.
    can_discard = can_execute

    return GovernanceReplayDetailResponse(
        entry=entry,
        policy_summary=policy_summary,
        correlation_id=entry.correlation_id,
        source=source,
        timeline=timeline,
        outcome=entry.outcome,
        error_type=row.error_type,
        error_message=row.error_message,
        can_execute=can_execute,
        can_discard=can_discard,
    )


# State errors that mean "nothing was attempted because the events are already delivered":
# informational for the operator, not a replay failure worth a HIGH notification.
_RECONCILED_ERROR_CODES = frozenset({REPLAY_ALREADY_DELIVERED, REPLAY_SUPERSEDED})


def execute_governance_replay(
    db: Session,
    replay_id: int,
    *,
    allow_redelivery: bool = False,
    request: Request | None = None,
) -> GovernanceReplayExecuteResponse:
    from app.replay import service as replay_service

    row = db.get(StreamReplayEvent, int(replay_id))
    retry_before = int(row.retry_count or 0) if row is not None else 0

    try:
        result = replay_service.execute_replay_event(
            db,
            int(replay_id),
            allow_redelivery=allow_redelivery,
            **({"request": request} if request is not None else {}),
        )
    except replay_service.ReplayEventNotFoundError as exc:
        raise GovernanceReplayNotFoundError(replay_id) from exc
    except replay_service.ReplayEventStateError as exc:
        if exc.error_code not in _RECONCILED_ERROR_CODES:
            _notify_replay_governance_events(
                db,
                replay_id=int(replay_id),
                outcome="failed",
                retry_count_before=retry_before,
                message=str(exc.message),
            )
        db.commit()
        return GovernanceReplayExecuteResponse(
            id=int(replay_id),
            outcome="failed",
            message=str(exc.message),
            status=None,
            error_code=str(exc.error_code),
        )
    except replay_service.ReplayInProgressError:
        return GovernanceReplayExecuteResponse(
            id=int(replay_id),
            outcome="failed",
            message=f"replay already in progress for event {replay_id}",
            status=None,
            error_code="REPLAY_IN_PROGRESS",
        )

    outcome = str(result.get("outcome") or "unknown")
    _notify_replay_governance_events(
        db,
        replay_id=int(replay_id),
        outcome=outcome,
        retry_count_before=retry_before,
        message=str(result.get("message") or ""),
    )
    db.commit()
    return GovernanceReplayExecuteResponse(
        id=int(replay_id),
        outcome=outcome,
        message=str(result.get("message") or ""),
        status=str(result.get("status") or ""),
    )


def bulk_execute_governance_replay(
    db: Session,
    ids: list[int],
    *,
    allow_redelivery: bool = False,
    request: Request | None = None,
) -> GovernanceReplayBulkResponse:
    from app.replay import service as replay_service

    results: list[GovernanceReplayBulkItemResult] = []
    succeeded = 0

    for replay_id in ids:
        try:
            result = replay_service.execute_replay_event(
                db,
                int(replay_id),
                allow_redelivery=allow_redelivery,
                **({"request": request} if request is not None else {}),
            )
            outcome = str(result.get("outcome") or "unknown")
            if outcome == "replayed":
                succeeded += 1
            results.append(
                GovernanceReplayBulkItemResult(
                    id=int(replay_id),
                    outcome=outcome,
                    message=str(result.get("message") or ""),
                    status=str(result.get("status") or ""),
                )
            )
            db.commit()
        except replay_service.ReplayEventNotFoundError:
            db.rollback()
            results.append(
                GovernanceReplayBulkItemResult(
                    id=int(replay_id),
                    outcome="failed",
                    message=f"replay event not found: {replay_id}",
                    error_code="REPLAY_EVENT_NOT_FOUND",
                )
            )
        except replay_service.ReplayEventStateError as exc:
            db.rollback()
            results.append(
                GovernanceReplayBulkItemResult(
                    id=int(replay_id),
                    outcome="failed",
                    message=str(exc.message),
                    error_code=str(exc.error_code),
                )
            )
        except replay_service.ReplayInProgressError:
            db.rollback()
            results.append(
                GovernanceReplayBulkItemResult(
                    id=int(replay_id),
                    outcome="failed",
                    message=f"replay already in progress for event {replay_id}",
                    error_code="REPLAY_IN_PROGRESS",
                )
            )
    failed = len(results) - succeeded
    return GovernanceReplayBulkResponse(
        total=len(results),
        succeeded=succeeded,
        failed=failed,
        results=results,
    )


def discard_governance_replay(
    db: Session, replay_id: int, *, request: Request | None = None
) -> GovernanceReplayExecuteResponse:
    """Discard (cancel) an open replay job without delivering anything (E-116).

    Reuses the replay engine's discard transition (pending|failed -> discarded, terminal);
    jobs that are replaying, replayed or already discarded are refused, never altered.
    """

    from app.replay import service as replay_service

    try:
        result = replay_service.discard_replay_event(db, int(replay_id), request=request)
    except replay_service.ReplayEventNotFoundError as exc:
        db.rollback()
        raise GovernanceReplayNotFoundError(replay_id) from exc
    except replay_service.ReplayEventStateError as exc:
        db.rollback()
        return GovernanceReplayExecuteResponse(
            id=int(replay_id),
            outcome="failed",
            message=str(exc.message),
            status=None,
            error_code=str(exc.error_code),
        )
    except replay_service.ReplayInProgressError:
        db.rollback()
        return GovernanceReplayExecuteResponse(
            id=int(replay_id),
            outcome="failed",
            message=f"replay already in progress for event {replay_id}",
            status=None,
            error_code="REPLAY_IN_PROGRESS",
        )
    db.commit()
    return GovernanceReplayExecuteResponse(
        id=int(replay_id),
        outcome="discarded",
        message="Replay job discarded; no events were delivered.",
        status=str(result.get("status") or ""),
    )


def bulk_discard_governance_replay(
    db: Session, ids: list[int], *, request: Request | None = None
) -> GovernanceReplayBulkResponse:
    results: list[GovernanceReplayBulkItemResult] = []
    succeeded = 0
    for replay_id in ids:
        try:
            single = discard_governance_replay(db, int(replay_id), request=request)
        except GovernanceReplayNotFoundError:
            results.append(
                GovernanceReplayBulkItemResult(
                    id=int(replay_id),
                    outcome="failed",
                    message=f"replay event not found: {replay_id}",
                    error_code="REPLAY_EVENT_NOT_FOUND",
                )
            )
            continue
        if single.outcome == "discarded":
            succeeded += 1
        results.append(
            GovernanceReplayBulkItemResult(
                id=single.id,
                outcome=single.outcome,
                message=single.message,
                status=single.status,
                error_code=single.error_code,
            )
        )
    return GovernanceReplayBulkResponse(
        total=len(results),
        succeeded=succeeded,
        failed=len(results) - succeeded,
        results=results,
    )
