"""BFS run 27: figures and causes on the operations pages."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from app.connectors.operations_service import get_connectors_operations_summary
from app.logs.models import DeliveryLog
from app.routes.models import Route
from app.routes.repository import disable_route, failure_policy_disable_reason
from app.runners.stream_loader import load_stream_context
from app.runtime.metrics_service import build_stream_runtime_metrics
from app.runtime.models import RuntimeStreamSnapshot
from app.runtime.operational_snapshot_repository import fetch_window_traffic
from app.runtime.operational_snapshot_service import build_operational_snapshot, classify_stream_health
from app.streams.models import Stream
from tests.test_stream_runner_e2e import (
    _build_runner,
    _delivery_logs,
    _FakePoller,
    _FakeWebhookSender,
    _seed_stream_runtime,
)

UTC = timezone.utc


@pytest.fixture
def db(db_session: Session) -> Session:
    return db_session


def _seed(db: Session, *, stream_type: str = "HTTP_API_POLLING", routes: int = 1) -> Stream:
    seeded = _seed_stream_runtime(db, failure_policies=["LOG_AND_CONTINUE"] * routes)
    stream = db.get(Stream, seeded["stream_id"])
    stream.stream_type = stream_type
    stream.status = "RUNNING"
    db.commit()
    return stream


def _log(db: Session, stream: Stream, stage: str, *, seconds_ago: int, run_id: str | None = None, **values) -> None:
    db.add(
        DeliveryLog(
            connector_id=stream.connector_id,
            stream_id=stream.id,
            stage=stage,
            level=values.pop("level", "INFO"),
            status=values.pop("status", "OK"),
            message=values.pop("message", stage),
            run_id=run_id,
            payload_sample=values.pop("payload_sample", {}),
            created_at=datetime.now(UTC) - timedelta(seconds=seconds_ago),
            **values,
        )
    )
    db.commit()


def _run(db: Session, stream: Stream, *, events: int, delivered: bool, seconds_ago: int) -> None:
    run_id = f"00000000-0000-4000-8000-{seconds_ago:012d}"
    if delivered:
        _log(db, stream, "route_send_success", seconds_ago=seconds_ago, run_id=run_id)
    _log(
        db,
        stream,
        "run_complete",
        seconds_ago=seconds_ago,
        run_id=run_id,
        payload_sample={
            "input_events": events,
            "success_events": events if delivered else 0,
            "checkpoint_updated": delivered,
        },
    )


def test_waiting_events_count_once_and_the_gap_closes_after_recovery(db: Session) -> None:
    """F-2744: every poll reads the waiting events again."""

    stream = _seed(db)
    _run(db, stream, events=4, delivered=True, seconds_ago=200)
    for ago in (150, 140, 130, 120):
        _run(db, stream, events=5, delivered=False, seconds_ago=ago)
    assert fetch_window_traffic(db) == (9, 4)

    snapshot = build_operational_snapshot(db)
    assert (snapshot.global_.incoming_events_5m, snapshot.global_.delivered_events_5m) == (9, 4)

    _run(db, stream, events=5, delivered=True, seconds_ago=60)
    assert fetch_window_traffic(db) == (9, 9)


def test_quiet_push_stream_is_idle_and_quiet_polling_stream_is_not(db: Session) -> None:
    """F-2745: nothing is wrong when a webhook sender has nothing to send."""

    now = datetime(2026, 12, 27, 4, 4, tzinfo=UTC)
    values = {
        "enabled": True,
        "status": "RUNNING",
        "last_success_at": now - timedelta(minutes=63),
        "last_error_at": None,
        "failure_rate_5m": 0.0,
        "now": now,
    }
    assert classify_stream_health(**values, push_ingest=True) == "IDLE"
    assert classify_stream_health(**values) == "DEGRADED"
    failed = {**values, "last_error_at": now - timedelta(minutes=5)}
    assert classify_stream_health(**failed, push_ingest=True) == "DEGRADED"


def test_quiet_push_stream_raises_no_problem_and_shows_its_true_last_run(db: Session) -> None:
    stream = _seed(db, stream_type="WEBHOOK_RECEIVER")
    last_post = datetime.now(UTC) - timedelta(minutes=63)
    db.merge(RuntimeStreamSnapshot(stream_id=stream.id, enabled=True, health_status="DEGRADED", last_success_at=last_post))
    db.commit()

    snapshot = build_operational_snapshot(db)
    assert [s.health_status for s in snapshot.streams if s.stream_id == stream.id] == ["IDLE"]
    assert [p for p in snapshot.problems if p.stream_id == stream.id] == []
    assert build_stream_runtime_metrics(db, stream.id).stream.last_run_at == last_post


def test_connector_list_names_the_source_for_a_source_failure(db: Session) -> None:
    """F-2747: the Destination works, only the source cannot be read."""

    stream = _seed(db)
    _log(db, stream, "route_send_success", seconds_ago=250)
    for ago in (90, 60, 30):
        _log(
            db,
            stream,
            "run_failed",
            seconds_ago=ago,
            level="ERROR",
            status="FAILED",
            error_code="SOURCE_FETCH_FAILED",
            message="Connection refused",
        )
    (row,) = get_connectors_operations_summary(db).connectors
    assert row.streams[0].primary_issue == "Source Error"
    assert row.streams[0].health in {"warning", "critical"}
    assert row.affected_destination_count == 0


def test_rejected_posts_are_a_source_problem(db: Session) -> None:
    """F-2749: the sender gets 401 for every post."""

    stream = _seed(db, stream_type="WEBHOOK_RECEIVER")
    _log(db, stream, "route_send_success", seconds_ago=400)
    for ago in (120, 100, 80):
        _log(
            db,
            stream,
            "webhook_auth_failed",
            seconds_ago=ago,
            level="WARN",
            status="REJECTED",
            error_code="WEBHOOK_AUTH_FAILED",
            http_status=401,
        )

    problems = [p for p in build_operational_snapshot(db).problems if p.error_code == "SOURCE_POSTS_REJECTED"]
    assert [p.stream_id for p in problems] == [stream.id]
    assert "3 posts were rejected in the last hour" in problems[0].message
    assert problems[0].connector_id == stream.connector_id

    rejected = build_stream_runtime_metrics(db, stream.id).stream.rejected_posts
    assert rejected is not None and rejected.count == 3 and rejected.first_at < rejected.last_at

    (row,) = get_connectors_operations_summary(db).connectors
    assert row.streams[0].primary_issue == "Posts rejected (HTTP 401)"
    assert row.streams[0].health == "warning"

    # An accepted post after the last rejected one ends the problem.
    _log(db, stream, "route_send_success", seconds_ago=5)
    assert not [p for p in build_operational_snapshot(db).problems if p.error_code == "SOURCE_POSTS_REJECTED"]


@pytest.mark.parametrize("by_policy", [True, False])
def test_events_missed_by_a_route_off_by_its_failure_policy_are_logged(db: Session, by_policy: bool) -> None:
    """F-2754: a Route that an operator turned off stays silent, as before."""

    stream = _seed(db, routes=2)
    off = db.query(Route).filter(Route.stream_id == stream.id).order_by(Route.id.desc()).first()
    disable_route(db, off.id, reason=failure_policy_disable_reason("HTTP 500") if by_policy else None)
    db.commit()
    runner = _build_runner(
        poller=_FakePoller(
            response={"items": [{"id": f"evt-{i}", "message": "x", "vendor": "MappedVendor"} for i in range(2)]}
        ),
        webhook_sender=_FakeWebhookSender(),
    )
    runner.run(load_stream_context(db, stream.id), db=db)

    skipped = [r for r in _delivery_logs(db, stream.id) if r.stage == "route_skip"]
    if not by_policy:
        assert skipped == []
        return
    (line,) = skipped
    assert (line.route_id, line.destination_id, line.status) == (off.id, off.destination_id, "SKIPPED")
    assert line.message.startswith("2 events were not sent: the failure policy turned this Route off.")
    assert line.payload_sample["event_count"] == 2
