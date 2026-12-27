"""Bulk PostgreSQL loaders for the virtual operational snapshot (no per-entity loops)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import BigInteger, Integer, case, cast, func, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.checkpoints.models import Checkpoint
from app.destinations.models import Destination
from app.logs.models import DeliveryLog
from app.routes.models import Route
from app.streams.models import Stream
from app.runtime.schemas import StreamSkippedSourceFiles

SUCCESS_STAGES = frozenset({"route_send_success", "route_retry_success"})
POLICY_DISPOSITION_STAGES = frozenset(
    {
        "delivery_disposition",
        "policy_blocked",
        "policy_review_required",
        "policy_quarantine",
    }
)
ROUTE_DIAGNOSTIC_FAILURE_STAGES = frozenset({
    "route_send_failed",
    "route_retry_failed",
    "route_unknown_failure_policy",
    "policy_blocked",
    "policy_review_required",
    "policy_quarantine",
})
# Destination/route delivery failures (PR #30). Keep route/destination aggregates
# delivery-only so source outages do not falsely attribute to destinations.
FAILURE_STAGES = frozenset(
    {"route_send_failed", "route_retry_failed", "route_unknown_failure_policy"}
)
# Stream posture also consumes run_failed (source/collection outage after retries).
# Idle / no_events paths never emit run_failed — only exhausted source failures do.
STREAM_FAILURE_STAGES = FAILURE_STAGES | frozenset({"run_failed"})
# Successful source collection (including legitimate empty/no-data) must advance
# stream last_success so recovery after an outage is visible without requiring a
# delivery. Keep EPS/window success delivery-only — do not count source_fetch as
# throughput.
STREAM_SUCCESS_STAGES = SUCCESS_STAGES | frozenset({"source_fetch"})
RETRY_STAGES = frozenset({"route_retry_success", "route_retry_failed"})
OUTCOME_STAGES = SUCCESS_STAGES | FAILURE_STAGES
STREAM_OUTCOME_STAGES = STREAM_SUCCESS_STAGES | STREAM_FAILURE_STAGES

UTC = timezone.utc
_WINDOW_1M = timedelta(minutes=1)
_WINDOW_5M = timedelta(minutes=5)
_MAX_LAST_OUTCOME_WINDOW = timedelta(hours=24)
_LAST_OUTCOME_STATEMENT_TIMEOUT_MS = 5000

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WindowAggregateRow:
    group_id: int
    success_count: int
    failure_count: int
    retry_count: int
    avg_latency_ms: float | None


@dataclass(frozen=True)
class LastOutcomeRow:
    group_id: int
    last_success_at: datetime | None
    last_failure_at: datetime | None
    last_error_message: str | None


@dataclass(frozen=True)
class StreamEntityRow:
    id: int
    name: str
    connector_id: int
    source_id: int
    enabled: bool
    status: str
    stream_type: str = ""


@dataclass(frozen=True)
class RouteEntityRow:
    id: int
    stream_id: int
    stream_name: str
    destination_id: int
    destination_name: str
    destination_type: str
    enabled: bool
    failure_policy: str


@dataclass(frozen=True)
class DestinationEntityRow:
    id: int
    name: str
    destination_type: str
    enabled: bool
    last_connectivity_test_success: bool | None = None


def snapshot_now() -> datetime:
    return datetime.now(UTC)


def is_success_stage(stage: str | None) -> bool:
    return stage in SUCCESS_STAGES


def is_failure_stage(stage: str | None) -> bool:
    return stage in FAILURE_STAGES


def is_stream_failure_stage(stage: str | None) -> bool:
    return stage in STREAM_FAILURE_STAGES


def is_retry_stage(stage: str | None) -> bool:
    return stage in RETRY_STAGES


def _event_count_expr():
    return func.greatest(
        1,
        func.coalesce(cast(DeliveryLog.payload_sample.op("->>")("event_count"), Integer), 1),
    )


def _window_clauses(
    since: datetime,
    until: datetime,
    *,
    outcome_stages: frozenset[str] = OUTCOME_STAGES,
) -> list:
    return [
        DeliveryLog.created_at >= since,
        DeliveryLog.created_at < until,
        DeliveryLog.stage.in_(outcome_stages),
        func.upper(func.coalesce(DeliveryLog.level, "")) != "DEBUG",
    ]


def _window_aggregate_exprs(
    group_col,
    *,
    failure_stages: frozenset[str] = FAILURE_STAGES,
    outcome_stages: frozenset[str] = OUTCOME_STAGES,
):
    ec = _event_count_expr()
    success_expr = case((DeliveryLog.stage.in_(SUCCESS_STAGES), ec), else_=0)
    failure_expr = case((DeliveryLog.stage.in_(failure_stages), ec), else_=0)
    retry_expr = case((DeliveryLog.stage.in_(RETRY_STAGES), 1), else_=0)
    latency_expr = case((DeliveryLog.stage.in_(outcome_stages), DeliveryLog.latency_ms))
    return [
        group_col.label("group_id"),
        func.coalesce(func.sum(success_expr), 0).label("success_count"),
        func.coalesce(func.sum(failure_expr), 0).label("failure_count"),
        func.coalesce(func.sum(retry_expr), 0).label("retry_count"),
        func.avg(latency_expr).label("avg_latency_ms"),
    ]


def _row_to_window_aggregate(row) -> WindowAggregateRow:
    lat = row.avg_latency_ms
    avg: float | None
    if lat is None:
        avg = None
    else:
        try:
            avg = float(lat)
        except (TypeError, ValueError):
            avg = None
    return WindowAggregateRow(
        group_id=int(row.group_id),
        success_count=int(row.success_count or 0),
        failure_count=int(row.failure_count or 0),
        retry_count=int(row.retry_count or 0),
        avg_latency_ms=avg,
    )


def fetch_stream_window_aggregates(
    db: Session, *, since: datetime, until: datetime
) -> dict[int, WindowAggregateRow]:
    # Throughput (success EPS) stays delivery-only; failures include run_failed so
    # source outages raise failure_rate without attributing delivery success to empty
    # source_fetch completions.
    rows = (
        db.query(
            *_window_aggregate_exprs(
                DeliveryLog.stream_id,
                failure_stages=STREAM_FAILURE_STAGES,
                outcome_stages=STREAM_OUTCOME_STAGES,
            )
        )
        .filter(*_window_clauses(since, until, outcome_stages=STREAM_OUTCOME_STAGES))
        .filter(DeliveryLog.stream_id.isnot(None))
        .group_by(DeliveryLog.stream_id)
        .all()
    )
    return {int(r.group_id): _row_to_window_aggregate(r) for r in rows}


def fetch_stream_input_window_counts(
    db: Session, *, since: datetime, until: datetime
) -> dict[int, int]:
    """Count source-ingested events once per Stream run, never once per Route.

    Each run_complete payload records input_events after extraction for polling
    and webhook sources alike. Route delivery logs are emitted for each Route,
    so summing delivery successes inflates Stream EPS on fan-out. Ignore legacy
    records without a valid numeric input count rather than inferring source
    activity from delivery fan-out.
    """

    raw_count = DeliveryLog.payload_sample.op("->>")("input_events")
    safe_count = case(
        (raw_count.op("~")(r"^[0-9]{1,15}$"), cast(raw_count, BigInteger)),
        else_=0,
    )
    rows = (
        db.query(
            DeliveryLog.stream_id.label("stream_id"),
            func.coalesce(func.sum(safe_count), 0).label("input_count"),
        )
        .filter(
            DeliveryLog.created_at >= since,
            DeliveryLog.created_at < until,
            DeliveryLog.stage == "run_complete",
            DeliveryLog.stream_id.isnot(None),
            func.upper(func.coalesce(DeliveryLog.level, "")) != "DEBUG",
        )
        .group_by(DeliveryLog.stream_id)
        .all()
    )
    return {int(r.stream_id): max(0, int(r.input_count or 0)) for r in rows}


def fetch_route_window_aggregates(
    db: Session, *, since: datetime, until: datetime
) -> dict[int, WindowAggregateRow]:
    rows = (
        db.query(*_window_aggregate_exprs(DeliveryLog.route_id))
        .filter(*_window_clauses(since, until))
        .filter(DeliveryLog.route_id.isnot(None))
        .group_by(DeliveryLog.route_id)
        .all()
    )
    return {int(r.group_id): _row_to_window_aggregate(r) for r in rows}


def fetch_destination_window_aggregates(
    db: Session, *, since: datetime, until: datetime
) -> dict[int, WindowAggregateRow]:
    rows = (
        db.query(*_window_aggregate_exprs(DeliveryLog.destination_id))
        .filter(*_window_clauses(since, until))
        .filter(DeliveryLog.destination_id.isnot(None))
        .group_by(DeliveryLog.destination_id)
        .all()
    )
    return {int(r.group_id): _row_to_window_aggregate(r) for r in rows}


def _last_outcome_since(*, now: datetime | None = None) -> datetime:
    ref = now if now is not None else snapshot_now()
    return ref - _MAX_LAST_OUTCOME_WINDOW


def _rows_to_last_outcomes(rows) -> dict[int, LastOutcomeRow]:
    out: dict[int, LastOutcomeRow] = {}
    for r in rows:
        if r[0] is None:
            continue
        gid = int(r[0])
        out[gid] = LastOutcomeRow(
            group_id=gid,
            last_success_at=r[1],
            last_failure_at=r[2],
            last_error_message=str(r[3]) if r[3] else None,
        )
    return out


def _fetch_last_outcomes(
    db: Session,
    *,
    group_column: str,
    group_ids: list[int],
    failure_stages: tuple[str, ...],
    outcome_stages: tuple[str, ...] | None = None,
    success_stages: tuple[str, ...] | None = None,
    since: datetime | None = None,
) -> dict[int, LastOutcomeRow]:
    """Bulk last success/failure timestamps and latest failure message per group.

    Scoped to ``group_ids`` and at most the last 24 hours of ``delivery_logs`` (or
    ``since`` when provided for incremental snapshot refresh). Uses index-friendly
    ``GROUP BY`` + ``MAX`` aggregates instead of wide CTE scans.
    """

    ids = sorted({int(g) for g in group_ids})
    if not ids:
        return {}

    since_bound = since if since is not None else _last_outcome_since()
    resolved_outcome_stages = (
        list(outcome_stages) if outcome_stages is not None else list(OUTCOME_STAGES)
    )
    resolved_success_stages = (
        list(success_stages) if success_stages is not None else list(SUCCESS_STAGES)
    )
    params = {
        "group_ids": ids,
        "since": since_bound,
        "outcome_stages": resolved_outcome_stages,
        "success_stages": resolved_success_stages,
        "failure_stages": list(failure_stages),
    }
    time_sql = text(
        f"""
        SELECT
            delivery_logs.{group_column} AS group_id,
            MAX(delivery_logs.created_at) FILTER (
                WHERE delivery_logs.stage = ANY(:success_stages)
            ) AS last_success_at,
            MAX(delivery_logs.created_at) FILTER (
                WHERE delivery_logs.stage = ANY(:failure_stages)
            ) AS last_failure_at
        FROM delivery_logs
        WHERE delivery_logs.{group_column} = ANY(:group_ids)
          AND delivery_logs.created_at >= :since
          AND delivery_logs.stage = ANY(:outcome_stages)
          AND UPPER(COALESCE(delivery_logs.level, '')) <> 'DEBUG'
        GROUP BY delivery_logs.{group_column}
        """
    )
    message_sql = text(
        f"""
        SELECT DISTINCT ON (delivery_logs.{group_column})
            delivery_logs.{group_column} AS group_id,
            delivery_logs.message AS last_error_message
        FROM delivery_logs
        WHERE delivery_logs.{group_column} = ANY(:group_ids)
          AND delivery_logs.created_at >= :since
          AND delivery_logs.stage = ANY(:failure_stages)
          AND UPPER(COALESCE(delivery_logs.level, '')) <> 'DEBUG'
        ORDER BY delivery_logs.{group_column} ASC, delivery_logs.created_at DESC
        """
    )
    time_rows: tuple = ()
    message_rows: tuple = ()
    try:
        db.execute(text(f"SET LOCAL statement_timeout = '{int(_LAST_OUTCOME_STATEMENT_TIMEOUT_MS)}ms'"))
        time_rows = db.execute(time_sql, params).fetchall()
        message_rows = db.execute(message_sql, params).fetchall()
    except OperationalError:
        db.rollback()
        logger.warning(
            "last_outcomes_degraded",
            extra={"stage": "last_outcomes_degraded", "group_column": group_column},
        )
        return {}
    finally:
        try:
            db.execute(text("SET LOCAL statement_timeout = '0'"))
        except OperationalError:
            db.rollback()

    messages_by_group = {
        int(r[0]): str(r[1]) if r[1] else None for r in message_rows if r[0] is not None
    }
    out: dict[int, LastOutcomeRow] = {}
    for r in time_rows:
        if r[0] is None:
            continue
        gid = int(r[0])
        out[gid] = LastOutcomeRow(
            group_id=gid,
            last_success_at=r[1],
            last_failure_at=r[2],
            last_error_message=messages_by_group.get(gid),
        )
    return out


@dataclass(frozen=True)
class SourceFailureRow:
    """Latest Source collection failure for a Stream, plus the latest successful fetch."""

    stream_id: int
    last_source_failure_at: datetime
    last_source_failure_message: str | None
    last_source_failure_http_status: int | None
    last_source_success_at: datetime | None


SOURCE_FETCH_FAILED_CODE = "SOURCE_FETCH_FAILED"


def fetch_stream_source_failures(
    db: Session,
    *,
    group_ids: list[int],
    since: datetime | None = None,
) -> dict[int, SourceFailureRow]:
    """Streams whose newest Source outcome is a ``SOURCE_FETCH_FAILED`` run failure.

    A Stream appears only when it has recorded Source failure evidence that is not
    superseded by a newer successful ``source_fetch``. No evidence (never polled)
    and zero traffic produce no row, so absence of data is never reported as a
    failure. Bounded to the same 24h log window as the other last-outcome reads.
    """

    ids = sorted({int(g) for g in group_ids})
    if not ids:
        return {}
    params = {
        "group_ids": ids,
        "since": since if since is not None else _last_outcome_since(),
        "code": SOURCE_FETCH_FAILED_CODE,
    }
    failure_sql = text(
        """
        SELECT DISTINCT ON (delivery_logs.stream_id)
            delivery_logs.stream_id AS stream_id,
            delivery_logs.created_at AS failed_at,
            delivery_logs.message AS message,
            delivery_logs.http_status AS http_status
        FROM delivery_logs
        WHERE delivery_logs.stream_id = ANY(:group_ids)
          AND delivery_logs.created_at >= :since
          AND delivery_logs.stage = 'run_failed'
          AND delivery_logs.error_code = :code
        ORDER BY delivery_logs.stream_id ASC, delivery_logs.created_at DESC
        """
    )
    success_sql = text(
        """
        SELECT delivery_logs.stream_id AS stream_id,
               MAX(delivery_logs.created_at) AS success_at
        FROM delivery_logs
        WHERE delivery_logs.stream_id = ANY(:group_ids)
          AND delivery_logs.created_at >= :since
          AND delivery_logs.stage = 'source_fetch'
          AND UPPER(COALESCE(delivery_logs.level, '')) <> 'DEBUG'
        GROUP BY delivery_logs.stream_id
        """
    )
    try:
        db.execute(text(f"SET LOCAL statement_timeout = '{int(_LAST_OUTCOME_STATEMENT_TIMEOUT_MS)}ms'"))
        failure_rows = db.execute(failure_sql, params).fetchall()
        success_rows = db.execute(success_sql, params).fetchall()
    except OperationalError:
        db.rollback()
        logger.warning(
            "source_failures_degraded",
            extra={"stage": "source_failures_degraded"},
        )
        return {}
    finally:
        try:
            db.execute(text("SET LOCAL statement_timeout = '0'"))
        except OperationalError:
            db.rollback()

    success_by_stream = {int(r[0]): r[1] for r in success_rows if r[0] is not None}
    out: dict[int, SourceFailureRow] = {}
    for r in failure_rows:
        if r[0] is None or r[1] is None:
            continue
        sid = int(r[0])
        success_at = success_by_stream.get(sid)
        if success_at is not None and success_at >= r[1]:
            continue  # Recovered: a newer successful fetch supersedes the failure.
        out[sid] = SourceFailureRow(
            stream_id=sid,
            last_source_failure_at=r[1],
            last_source_failure_message=str(r[2]) if r[2] else None,
            last_source_failure_http_status=int(r[3]) if r[3] is not None else None,
            last_source_success_at=success_at,
        )
    return out


@dataclass(frozen=True)
class RejectedPostsRow:
    """Webhook posts of the last hour that were refused because of a wrong or missing secret."""

    stream_id: int
    count: int
    first_at: datetime
    last_at: datetime


REJECTED_POSTS_WINDOW = timedelta(hours=1)


def fetch_rejected_webhook_posts(db: Session, *, stream_ids: list[int] | None = None) -> dict[int, RejectedPostsRow]:
    """Count the 401 answers to webhook senders per Stream (BFS F-2749)."""

    if stream_ids is not None and not stream_ids:
        return {}
    query = db.query(
        DeliveryLog.stream_id,
        func.count(DeliveryLog.id),
        func.min(DeliveryLog.created_at),
        func.max(DeliveryLog.created_at),
    ).filter(
        DeliveryLog.stage == "webhook_auth_failed",
        DeliveryLog.created_at >= datetime.now(timezone.utc) - REJECTED_POSTS_WINDOW,
        DeliveryLog.stream_id.isnot(None),
    )
    if stream_ids is not None:
        query = query.filter(DeliveryLog.stream_id.in_(stream_ids))
    try:
        rows = query.group_by(DeliveryLog.stream_id).all()
    except OperationalError:
        db.rollback()
        logger.warning("rejected_posts_degraded", extra={"stage": "rejected_posts_degraded"})
        return {}
    return {
        int(r[0]): RejectedPostsRow(stream_id=int(r[0]), count=int(r[1]), first_at=r[2], last_at=r[3]) for r in rows
    }


def fetch_skipped_source_files(db: Session, *, stream_id: int) -> StreamSkippedSourceFiles | None:
    """Files the Stream could not read completely in the last hour, each counted once (F-2820).

    A file at the end of the listing is read again at every poll until a newer one arrives.
    """

    rows = (
        db.query(DeliveryLog.message, DeliveryLog.created_at, DeliveryLog.payload_sample)
        .filter(
            DeliveryLog.stream_id == int(stream_id),
            DeliveryLog.stage == "source_item_skipped",
            DeliveryLog.created_at >= datetime.now(timezone.utc) - REJECTED_POSTS_WINDOW,
        )
        .order_by(DeliveryLog.id.desc())
        .limit(200)
        .all()
    )
    if not rows:
        return None
    named: dict[str, str] = {}
    for row in rows:
        items = (row.payload_sample or {}).get("skipped_items")
        for item in items if isinstance(items, list) else []:
            named.setdefault(str(item.get("item")), str(item.get("reason")))
    if not named:
        return StreamSkippedSourceFiles(count=len(rows), last_at=rows[0].created_at, message=str(rows[0].message))
    shown = "; ".join(f"{name}: {reason}" for name, reason in list(named.items())[:3])
    more = f"; and {len(named) - 3} more" if len(named) > 3 else ""
    return StreamSkippedSourceFiles(count=len(named), last_at=rows[0].created_at, message=f"{shown}{more}")


def fetch_window_traffic(db: Session, *, window_seconds: int = 300) -> tuple[int, int] | None:
    """Incoming and delivered source events of the window, each event counted once.

    A run that delivered nothing and kept its checkpoint reads the same events again at the
    next poll, so only the newest such run counts, and only while no later run finished
    (BFS F-2744).
    """

    sql = text(
        """
        WITH runs AS (
            SELECT id, stream_id, run_id, created_at,
                   CASE WHEN payload_sample ->> 'input_events' ~ '^[0-9]+$'
                        THEN (payload_sample ->> 'input_events')::bigint ELSE 0 END AS input_events,
                   NOT (COALESCE(payload_sample ->> 'success_events', '') = '0'
                        AND COALESCE(payload_sample ->> 'checkpoint_updated', 'false') <> 'true') AS done
            FROM delivery_logs
            WHERE stage = 'run_complete'
              AND created_at >= :since
              AND UPPER(COALESCE(level, '')) <> 'DEBUG'
        ),
        ranked AS (
            SELECT runs.*,
                   MAX(id) FILTER (WHERE done) OVER (PARTITION BY stream_id) AS last_done,
                   MAX(id) FILTER (WHERE NOT done) OVER (PARTITION BY stream_id) AS last_open
            FROM runs
            WHERE input_events > 0
        )
        SELECT COALESCE(SUM(input_events) FILTER (
                   WHERE done OR (id = last_open AND id > COALESCE(last_done, 0))), 0),
               COALESCE(SUM(input_events) FILTER (
                   WHERE done AND EXISTS (
                       SELECT 1 FROM delivery_logs sent
                       WHERE sent.stream_id = ranked.stream_id
                         AND sent.run_id = ranked.run_id
                         AND sent.stage = ANY(:success_stages)
                         AND sent.created_at >= ranked.created_at - INTERVAL '1 hour')), 0)
        FROM ranked
        """
    )
    try:
        row = db.execute(
            sql,
            {
                "since": datetime.now(timezone.utc) - timedelta(seconds=int(window_seconds)),
                "success_stages": sorted(SUCCESS_STAGES),
            },
        ).first()
    except OperationalError:
        db.rollback()
        logger.warning("window_traffic_degraded", extra={"stage": "window_traffic_degraded"})
        return None
    return (int(row[0]), int(row[1])) if row is not None else None


def fetch_connector_names(db: Session, *, connector_ids: list[int]) -> dict[int, str]:
    """Connector display names for attribution (bulk, one query)."""

    from app.connectors.models import Connector

    ids = sorted({int(c) for c in connector_ids if c is not None})
    if not ids:
        return {}
    return {
        int(row[0]): str(row[1])
        for row in db.query(Connector.id, Connector.name).filter(Connector.id.in_(ids)).all()
    }


def fetch_stream_last_outcomes(
    db: Session, *, group_ids: list[int] | None = None
) -> dict[int, LastOutcomeRow]:
    ids = group_ids
    if ids is None:
        ids = [int(r[0]) for r in db.query(Stream.id).order_by(Stream.id.asc()).all()]
    return _fetch_last_outcomes(
        db,
        group_column="stream_id",
        group_ids=ids,
        failure_stages=tuple(STREAM_FAILURE_STAGES),
        outcome_stages=tuple(STREAM_OUTCOME_STAGES),
        success_stages=tuple(STREAM_SUCCESS_STAGES),
    )


def fetch_route_last_outcomes(
    db: Session, *, group_ids: list[int] | None = None
) -> dict[int, LastOutcomeRow]:
    ids = group_ids
    if ids is None:
        ids = [int(r[0]) for r in db.query(Route.id).order_by(Route.id.asc()).all()]
    return _fetch_last_outcomes(
        db,
        group_column="route_id",
        group_ids=ids,
        failure_stages=tuple(ROUTE_DIAGNOSTIC_FAILURE_STAGES),
        outcome_stages=tuple(SUCCESS_STAGES | ROUTE_DIAGNOSTIC_FAILURE_STAGES),
    )


def fetch_destination_last_outcomes(
    db: Session, *, group_ids: list[int] | None = None
) -> dict[int, LastOutcomeRow]:
    ids = group_ids
    if ids is None:
        ids = [int(r[0]) for r in db.query(Destination.id).order_by(Destination.id.asc()).all()]
    return _fetch_last_outcomes(
        db,
        group_column="destination_id",
        group_ids=ids,
        failure_stages=tuple(FAILURE_STAGES),
    )


def load_all_streams(db: Session) -> list[StreamEntityRow]:
    rows = db.query(
        Stream.id,
        Stream.name,
        Stream.connector_id,
        Stream.source_id,
        Stream.enabled,
        Stream.status,
        Stream.stream_type,
    ).order_by(Stream.id.asc())
    return [
        StreamEntityRow(
            id=int(r[0]),
            name=str(r[1]),
            connector_id=int(r[2]),
            source_id=int(r[3]),
            enabled=bool(r[4]),
            status=str(r[5] or ""),
            stream_type=str(r[6] or ""),
        )
        for r in rows.all()
    ]


def load_all_routes(db: Session) -> list[RouteEntityRow]:
    rows = (
        db.query(
            Route.id,
            Route.stream_id,
            Stream.name,
            Route.destination_id,
            Destination.name,
            Destination.destination_type,
            Route.enabled,
            Route.failure_policy,
        )
        .join(Stream, Stream.id == Route.stream_id)
        .join(Destination, Destination.id == Route.destination_id)
        .order_by(Route.id.asc())
        .all()
    )
    return [
        RouteEntityRow(
            id=int(r[0]),
            stream_id=int(r[1]),
            stream_name=str(r[2]),
            destination_id=int(r[3]),
            destination_name=str(r[4]),
            destination_type=str(r[5] or ""),
            enabled=bool(r[6]),
            failure_policy=str(r[7] or ""),
        )
        for r in rows
    ]


def load_all_destinations(db: Session) -> list[DestinationEntityRow]:
    rows = db.query(
        Destination.id,
        Destination.name,
        Destination.destination_type,
        Destination.enabled,
        Destination.last_connectivity_test_success,
    ).order_by(Destination.id.asc())
    return [
        DestinationEntityRow(
            id=int(r[0]),
            name=str(r[1]),
            destination_type=str(r[2] or ""),
            enabled=bool(r[3]),
            last_connectivity_test_success=r[4],
        )
        for r in rows.all()
    ]


def load_checkpoints_by_stream(db: Session) -> dict[int, Checkpoint]:
    rows = db.query(Checkpoint).all()
    return {int(cp.stream_id): cp for cp in rows}


def count_routes_per_stream(db: Session) -> dict[int, int]:
    rows = (
        db.query(Route.stream_id, func.count(Route.id))
        .group_by(Route.stream_id)
        .all()
    )
    return {int(sid): int(cnt) for sid, cnt in rows}


def count_routes_per_destination(db: Session) -> dict[int, int]:
    rows = (
        db.query(Route.destination_id, func.count(Route.id))
        .group_by(Route.destination_id)
        .all()
    )
    return {int(did): int(cnt) for did, cnt in rows}


@dataclass(frozen=True)
class PhysicalOperationalRows:
    """Entity metadata plus denormalized runtime_*_snapshot rows for API assembly."""

    now: datetime
    streams: list[StreamEntityRow]
    routes: list[RouteEntityRow]
    destinations: list[DestinationEntityRow]
    stream_snapshots: dict[int, object]
    route_snapshots: dict[int, object]
    destination_snapshots: dict[int, object]
    checkpoints: dict[int, Checkpoint]
    routes_per_stream: dict[int, int]
    routes_per_destination: dict[int, int]


def load_physical_operational_rows(db: Session) -> PhysicalOperationalRows | None:
    """Load a fresh, complete physical model; otherwise use bounded aggregates."""

    from app.config import settings
    from app.runtime.models import (
        RuntimeDestinationSnapshot,
        RuntimeRouteSnapshot,
        RuntimeStreamSnapshot,
    )
    from app.runtime.runtime_snapshot_repository import read_model_is_current

    if not bool(getattr(settings, "GDC_RUNTIME_OPERATIONAL_SNAPSHOT_READ_MODEL_ENABLED", True)):
        return None
    now = snapshot_now()
    if not read_model_is_current(db, now=now):
        return None

    streams = load_all_streams(db)
    routes = load_all_routes(db)
    destinations = load_all_destinations(db)
    return PhysicalOperationalRows(
        now=now,
        streams=streams,
        routes=routes,
        destinations=destinations,
        stream_snapshots={int(r.stream_id): r for r in db.query(RuntimeStreamSnapshot).all()},
        route_snapshots={int(r.route_id): r for r in db.query(RuntimeRouteSnapshot).all()},
        destination_snapshots={
            int(r.destination_id): r for r in db.query(RuntimeDestinationSnapshot).all()
        },
        checkpoints=load_checkpoints_by_stream(db),
        routes_per_stream=count_routes_per_stream(db),
        routes_per_destination=count_routes_per_destination(db),
    )


@dataclass(frozen=True)
class OperationalSnapshotBulkData:
    now: datetime
    since_1m: datetime
    since_5m: datetime
    streams: list[StreamEntityRow]
    routes: list[RouteEntityRow]
    destinations: list[DestinationEntityRow]
    checkpoints: dict[int, Checkpoint]
    routes_per_stream: dict[int, int]
    routes_per_destination: dict[int, int]
    stream_agg_1m: dict[int, WindowAggregateRow]
    stream_agg_5m: dict[int, WindowAggregateRow]
    stream_input_1m: dict[int, int]
    stream_input_5m: dict[int, int]
    route_agg_1m: dict[int, WindowAggregateRow]
    route_agg_5m: dict[int, WindowAggregateRow]
    destination_agg_1m: dict[int, WindowAggregateRow]
    destination_agg_5m: dict[int, WindowAggregateRow]
    stream_last: dict[int, LastOutcomeRow]
    route_last: dict[int, LastOutcomeRow]
    destination_last: dict[int, LastOutcomeRow]


def load_operational_snapshot_bulk_data(db: Session) -> OperationalSnapshotBulkData:
    """Single entry point: fixed query count regardless of entity cardinality."""

    now = snapshot_now()
    since_1m = now - _WINDOW_1M
    since_5m = now - _WINDOW_5M
    streams = load_all_streams(db)
    routes = load_all_routes(db)
    destinations = load_all_destinations(db)
    stream_ids = [s.id for s in streams]
    route_ids = [r.id for r in routes]
    destination_ids = [d.id for d in destinations]
    bulk = OperationalSnapshotBulkData(
        now=now,
        since_1m=since_1m,
        since_5m=since_5m,
        streams=streams,
        routes=routes,
        destinations=destinations,
        checkpoints=load_checkpoints_by_stream(db),
        routes_per_stream=count_routes_per_stream(db),
        routes_per_destination=count_routes_per_destination(db),
        stream_agg_1m=fetch_stream_window_aggregates(db, since=since_1m, until=now),
        stream_agg_5m=fetch_stream_window_aggregates(db, since=since_5m, until=now),
        stream_input_1m=fetch_stream_input_window_counts(db, since=since_1m, until=now),
        stream_input_5m=fetch_stream_input_window_counts(db, since=since_5m, until=now),
        route_agg_1m=fetch_route_window_aggregates(db, since=since_1m, until=now),
        route_agg_5m=fetch_route_window_aggregates(db, since=since_5m, until=now),
        destination_agg_1m=fetch_destination_window_aggregates(db, since=since_1m, until=now),
        destination_agg_5m=fetch_destination_window_aggregates(db, since=since_5m, until=now),
        stream_last=fetch_stream_last_outcomes(db, group_ids=stream_ids),
        route_last=fetch_route_last_outcomes(db, group_ids=route_ids),
        destination_last=fetch_destination_last_outcomes(db, group_ids=destination_ids),
    )

    # Window metrics expire; last outcomes are historical metadata. Retain older
    # outcomes beyond the bounded log scan, but always prefer newer log evidence.
    from app.config import settings
    from app.runtime.runtime_snapshot_repository import (
        _load_existing_destination_last_outcomes,
        _load_existing_route_last_outcomes,
        _load_existing_stream_last_outcomes,
        _merge_last_outcome,
        read_model_is_populated,
    )

    if bool(getattr(settings, "GDC_RUNTIME_OPERATIONAL_SNAPSHOT_READ_MODEL_ENABLED", True)) and read_model_is_populated(db):
        histories = (
            (streams, bulk.stream_last, _load_existing_stream_last_outcomes(db)),
            (routes, bulk.route_last, _load_existing_route_last_outcomes(db)),
            (destinations, bulk.destination_last, _load_existing_destination_last_outcomes(db)),
        )
        for entities, current, retained in histories:
            for entity in entities:
                merged = _merge_last_outcome(retained.get(entity.id), current.get(entity.id))
                if merged is not None:
                    current[entity.id] = merged
    return bulk
