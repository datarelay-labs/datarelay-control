"""BFS F-203: an idle push stream keeps its last delivery time on the Connectors page."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app.connectors.operations_service import get_connectors_operations_summary
from app.runtime.models import RuntimeStreamSnapshot
from tests.test_stream_runner_e2e import _seed_stream_runtime


def test_last_delivery_comes_from_the_stream_snapshot_when_no_recent_outcome(db_session: Session) -> None:
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    delivered_at = datetime.now(UTC) - timedelta(minutes=9)
    db_session.add(RuntimeStreamSnapshot(stream_id=stream_id, last_success_at=delivered_at))
    db_session.commit()

    summary = get_connectors_operations_summary(db_session, window="1h")
    stream_rows = [s for row in summary.connectors for s in row.streams if s.stream_id == stream_id]
    assert len(stream_rows) == 1
    assert stream_rows[0].last_success_at is not None
    assert abs((stream_rows[0].last_success_at - delivered_at).total_seconds()) < 1
    connector = next(row for row in summary.connectors if any(s.stream_id == stream_id for s in row.streams))
    assert connector.last_event_at is not None


def _running_stream_with_snapshot(db_session: Session, delivered_at: datetime) -> int:
    from app.streams.models import Stream

    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    stream = db_session.get(Stream, stream_id)
    stream.status = "RUNNING"
    db_session.add(RuntimeStreamSnapshot(stream_id=stream_id, last_success_at=delivered_at))
    db_session.commit()
    return stream_id


def _stream_row(db_session: Session, stream_id: int):
    summary = get_connectors_operations_summary(db_session, window="1h")
    return next(s for row in summary.connectors for s in row.streams if s.stream_id == stream_id)


def test_idle_push_stream_delivered_inside_the_window_is_not_no_data(db_session: Session) -> None:
    """BFS F-302: a webhook stream idle 13 minutes after a delivery is not "No Data (1h)"."""

    stream_id = _running_stream_with_snapshot(db_session, datetime.now(UTC) - timedelta(minutes=13))
    assert _stream_row(db_session, stream_id).primary_issue is None


def test_stream_silent_past_the_window_still_reads_no_data(db_session: Session) -> None:
    stream_id = _running_stream_with_snapshot(db_session, datetime.now(UTC) - timedelta(hours=2))
    assert _stream_row(db_session, stream_id).primary_issue == "No Data (1h)"
