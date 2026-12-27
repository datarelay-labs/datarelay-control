"""BFS run 27: status and figures after a delivery failure ended."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from app.logs.incremental_aggregates import (
    clear_incremental_delivery_log_aggregate_cache,
    ingest_delivery_log_row,
    last_event_times,
)
from app.logs.models import DeliveryLog
from app.runners.stream_loader import load_stream_context
from app.runtime.operational_snapshot_service import (
    _build_problems,
    build_operational_snapshot,
    classify_destination_health,
    classify_stream_health,
)
from tests.test_incremental_delivery_log_aggregates import _log, _seed_hierarchy
from tests.test_stream_runner_e2e import (
    _build_runner,
    _delivery_logs,
    _FakePoller,
    _RetryAwareWebhookSender,
    _seed_stream_runtime,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 27, 4, 10, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    clear_incremental_delivery_log_aggregate_cache()
    yield
    clear_incremental_delivery_log_aggregate_cache()


@pytest.fixture
def db(db_session: Session) -> Session:
    return db_session


def _last_times(db: Session, route_id: int) -> tuple[datetime | None, datetime | None]:
    now = datetime.now(UTC)
    return last_event_times(
        db, since=now - timedelta(hours=1), until=now, stream_id=None, route_id=route_id, destination_id=None
    )


def test_successful_retry_logs_the_number_of_delivered_events(db: Session) -> None:
    seeded = _seed_stream_runtime(db, failure_policies=["RETRY_AND_BACKOFF"])
    context = load_stream_context(db, seeded["stream_id"])
    context.routes[0]["retry_count"] = 2
    context.routes[0]["backoff_seconds"] = 0
    items = [{"id": f"evt-{i}", "message": "ok", "vendor": "MappedVendor"} for i in range(3)]
    sender = _RetryAwareWebhookSender({"https://receiver-0.example.com/events": 1})
    _build_runner(poller=_FakePoller(response={"items": items}), webhook_sender=sender).run(context, db=db)  # type: ignore[arg-type]

    counts = {r.stage: (r.payload_sample or {}).get("event_count") for r in _delivery_logs(db, seeded["stream_id"])}
    assert counts["route_send_failed"] == 3
    assert counts["route_retry_success"] == 3


def test_last_success_written_by_another_process_is_not_skipped(db: Session) -> None:
    """F-2751: a row ingested in this process must not hide rows it has not read yet."""

    ids = _seed_hierarchy(db)
    now = datetime.now(UTC)
    _log(db, ids=ids, stage="route_send_failed", created_at=now - timedelta(minutes=9))
    db.commit()
    assert _last_times(db, ids["route_id"])[1] is None

    success_at = now - timedelta(minutes=5)
    _log(db, ids=ids, stage="route_send_success", created_at=success_at)
    db.flush()
    _log(db, ids=ids, stage="run_complete", created_at=now - timedelta(minutes=4))
    db.commit()
    ingest_delivery_log_row(db.query(DeliveryLog).order_by(DeliveryLog.id.desc()).first())
    _log(db, ids=ids, stage="run_complete", created_at=now - timedelta(minutes=3))
    db.commit()

    assert _last_times(db, ids["route_id"])[1] == success_at


def test_row_committed_after_a_higher_id_was_read_is_found(db: Session) -> None:
    ids = _seed_hierarchy(db)
    now = datetime.now(UTC)
    _log(db, ids=ids, stage="run_complete", created_at=now - timedelta(minutes=9))
    db.commit()
    first_id = int(db.query(DeliveryLog.id).scalar())
    late = DeliveryLog(
        id=first_id + 1,
        stream_id=ids["stream_id"],
        route_id=ids["route_id"],
        destination_id=ids["destination_id"],
        stage="route_send_success",
        level="INFO",
        status="OK",
        message="late",
        payload_sample={},
        retry_count=0,
        created_at=now - timedelta(minutes=5),
    )
    for offset in (2, 3):
        db.add(
            DeliveryLog(
                id=first_id + offset,
                stream_id=ids["stream_id"],
                stage="run_complete",
                level="INFO",
                status="OK",
                message="run",
                payload_sample={},
                retry_count=0,
                created_at=now - timedelta(minutes=6 - offset),
            )
        )
        if offset == 3:
            db.add(late)
        db.commit()
        _last_times(db, ids["route_id"])

    assert _last_times(db, ids["route_id"])[1] == now - timedelta(minutes=5)


def _stream_health(**changes: object) -> str:
    values: dict[str, object] = {
        "enabled": True,
        "status": "RUNNING",
        "last_success_at": NOW,
        "last_error_at": NOW - timedelta(minutes=1),
        "failure_rate_5m": 65.2,
        "failed_route_count": 1,
        "healthy_route_count": 4,
        "route_count": 5,
        "failing_route_count": 0,
        "now": NOW,
    }
    return classify_stream_health(**{**values, **changes})  # type: ignore[arg-type]


def test_recovered_stream_is_not_in_error() -> None:
    """F-2748: Routes that only retried in the last minutes do not keep the Stream in ERROR."""

    assert _stream_health() == "DEGRADED"
    assert _stream_health(failing_route_count=1) == "ERROR"
    assert _stream_health(last_success_at=NOW - timedelta(minutes=2)) == "ERROR"


def test_recovered_stream_problem_says_that_it_works_again() -> None:
    stream = SimpleNamespace(
        stream_id=2,
        stream_name="orders",
        enabled=True,
        status="RUNNING",
        health_status="DEGRADED",
        failure_rate_5m=65.2,
        checkpoint_lag_seconds=None,
        last_error_message="Connection refused",
        last_error_at=NOW - timedelta(minutes=2),
        last_success_at=NOW,
    )
    (problem,) = _build_problems(stream_snapshots=[stream], route_snapshots=[], destination_snapshots=[], now=NOW)  # type: ignore[list-item]
    assert problem.severity == "warning"
    assert problem.title == "Stream orders recovered after failures in the last 5 minutes"
    assert problem.message.startswith("Working again: the last failure was at 04:08:00 UTC")


def test_destination_is_not_healthy_after_its_only_route_was_turned_off() -> None:
    """F-2753: the last delivery failed and nothing worked since."""

    def health(error_at: datetime, success_at: datetime) -> str:
        return classify_destination_health(
            enabled=True, route_healths=["IDLE"], last_success_at=success_at, last_error_at=error_at, now=NOW
        )

    assert health(NOW - timedelta(minutes=1), NOW - timedelta(minutes=6)) == "ERROR"
    assert health(NOW - timedelta(days=1), NOW - timedelta(days=2)) == "IDLE"
    assert health(NOW - timedelta(minutes=6), NOW - timedelta(minutes=1)) == "HEALTHY"


def test_snapshot_marks_a_route_turned_off_by_its_failure_policy(db: Session) -> None:
    from app.routes.models import Route
    from app.routes.repository import AUTO_DISABLE_REASON_PREFIX

    ids = _seed_hierarchy(db)
    route = db.get(Route, ids["route_id"])
    assert route is not None
    route.enabled = False
    route.disable_reason = f"{AUTO_DISABLE_REASON_PREFIX}: Connection refused"
    _log(db, ids=ids, stage="route_send_failed", created_at=datetime.now(UTC) - timedelta(minutes=1), level="ERROR")
    db.commit()

    snapshot = build_operational_snapshot(db)
    assert [r.turned_off_by_failure_policy for r in snapshot.routes if r.route_id == ids["route_id"]] == [True]
    assert [d.health_status for d in snapshot.destinations if d.destination_id == ids["destination_id"]] == ["ERROR"]
