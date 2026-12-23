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
