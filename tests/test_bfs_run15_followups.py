"""Regressions for the defects of Browser Feature Scenario run 15 (F-1501 .. F-1506)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.backfill.http_window import NO_TIME_FILTER_MESSAGE, SAVED_POSITION_MESSAGE, events_in_window, http_backfill_refusal
from app.backup.export_builder import build_workspace_export
from app.delivery.syslog_tls import TlsPeerRejectedError
from app.governance_operations.service import get_governance_operations_queue
from app.http.shared_request_builder import build_shared_http_request
from app.logs.models import DeliveryLog
from app.protection.operator_workflow import _acknowledged_finding_for_path
from app.quarantine.models import StreamQuarantineEvent
from app.sensitive_detection.operator_workflow import (
    acknowledge_sensitive_finding,
    build_sensitive_summary,
    list_sensitive_findings,
)
from app.sources.models import Source
from app.streams.models import Stream
from tests.test_bfs_run13_findings import _held, _poll
from tests.test_bfs_run14_followups import _finding
from tests.test_stream_runner_e2e import _build_runner, _FakePoller, _FakeWebhookSender, _seed_stream_runtime
from tests.test_webhook_receiver_ingest import _seed_webhook_stream, client  # noqa: F401

START = datetime(2026, 12, 1, tzinfo=timezone.utc)
END = datetime(2026, 12, 8, tzinfo=timezone.utc)
WINDOW = {"gdc_backfill_start_iso": "2026-12-01T00:00:00Z", "gdc_backfill_end_iso": "2026-12-08T00:00:00Z"}
TIMESTAMP_FIELD = {"mode": "Timestamp", "cursor_path": "$.items[*].at"}


# --- F-1501 -----------------------------------------------------------------


def _hold(db: Session, stream_id: int, path: str, **changes: Any) -> StreamQuarantineEvent:
    now = datetime.now(timezone.utc)
    values: dict[str, Any] = {
        "stream_id": stream_id,
        "quarantine_reason": "policy:require_review:review",
        "quarantine_source": "policy",
        "status": "quarantined",
        "protected_payload_json": {"events": [{"id": "1"}]},
        "metadata_json": {"held_fields": [{"field_path": path, "source_path": "$.raw.ssn", "sensitive": True}]},
        "created_at": now,
        "updated_at": now,
    }
    row = StreamQuarantineEvent(**{**values, **changes})
    db.add(row)
    db.flush()
    return row


def test_a_field_that_holds_an_event_is_listed_after_one_run(
    monkeypatch: pytest.MonkeyPatch, db_session: Session
) -> None:
    monkeypatch.setattr("app.config.settings.GDC_SENSITIVE_DETECTION_CONFIRM_RUNS", 2)
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    held = _finding(db_session, stream_id, field_path="$.ssn", status="open", confirm_run_count=1)
    _finding(db_session, stream_id, field_path="$.phone", status="open", confirm_run_count=1)
    assert list_sensitive_findings(db_session, stream_id) == []

    event = _hold(db_session, stream_id, "$.ssn")
    assert [row.field_path for row in list_sensitive_findings(db_session, stream_id)] == ["$.ssn"]
    assert build_sensitive_summary(db_session, stream_id)["open_count"] == 1

    # The decision survives the release of the event: protection can be applied afterwards.
    acknowledge_sensitive_finding(db_session, stream_id=stream_id, finding_id=held.id, actor_username="op")
    event.status = "released"
    db_session.flush()
    assert _acknowledged_finding_for_path(
        db_session, stream_id=stream_id, source_finding_id=held.id, path="$.ssn"
    ) is held


# --- F-1503 -----------------------------------------------------------------


def _params(params: dict[str, str], checkpoint: dict[str, Any], **config: Any) -> dict[str, Any]:
    plan = build_shared_http_request(
        source_config={"base_url": "https://api.example.com"},
        stream_config={"endpoint": "/events", "event_array_path": "$.items", "params": params, **config},
        mode="runtime",
        checkpoint_value=checkpoint,
    )
    return plan.params


@pytest.mark.parametrize(
    ("saved", "expected"),
    [
        ("2026-07-16T00:00:00Z", "2026-12-01T00:00:00Z"),
        (1784160000, "1796083200"),
        (1784160000000, "1796083200000"),
        (None, "2026-12-01T00:00:00Z"),
    ],
)
def test_backfill_request_uses_the_selected_window(saved: Any, expected: str) -> None:
    checkpoint = {**WINDOW, **({"last_timestamp": saved, "cursor": saved} if saved is not None else {})}
    rendered = _params(
        {"from": "{{checkpoint.last_timestamp}}", "to": "{{now}}", "a": "{{start_ts}}", "b": "{{end_ts}}"}, checkpoint
    )
    assert str(rendered["from"]) == expected
    assert (rendered["to"], rendered["a"], rendered["b"]) == (
        "2026-12-08T00:00:00Z",
        "2026-12-01T00:00:00Z",
        "2026-12-08T00:00:00Z",
    )


def test_normal_run_still_starts_at_the_checkpoint() -> None:
    rendered = _params({"from": "{{checkpoint.last_timestamp}}"}, {"last_timestamp": "2026-07-16T00:00:00Z"})
    assert rendered["from"] == "2026-07-16T00:00:00Z"


@pytest.mark.parametrize(
    ("config", "checkpoint", "refusal"),
    [
        ({"params": {"since": "{{start_ts}}"}}, None, None),
        ({"params": {"since": "{{checkpoint.last_timestamp}}"}}, {"last_timestamp": "2026-07-16T00:00:00Z"}, None),
        ({"checkpoint": TIMESTAMP_FIELD, "event_array_path": "$.items"}, None, None),
        ({"params": {"after": "{{checkpoint.cursor}}"}}, {"cursor": "opaque-token"}, SAVED_POSITION_MESSAGE),
        ({"params": {"after": "{{checkpoint.last_event_id}}"}}, {"last_event_id": "evt-9"}, SAVED_POSITION_MESSAGE),
        ({"params": {"limit": "100"}}, None, NO_TIME_FILTER_MESSAGE),
        # The wizard keeps the text the operator typed; only the request itself counts.
        ({"runtime_ui": {"draft": "since={{start_ts}}"}}, None, NO_TIME_FILTER_MESSAGE),
    ],
)
def test_backfill_is_refused_when_no_time_can_be_selected(
    config: dict[str, Any], checkpoint: dict[str, Any] | None, refusal: str | None
) -> None:
    assert http_backfill_refusal(config, checkpoint) == refusal


def test_events_outside_the_window_are_dropped() -> None:
    events = [
        {"id": "before", "at": "2026-07-16T00:00:00Z"},
        {"id": "inside", "at": "2026-12-03T00:00:00Z"},
        {"id": "after", "at": "2026-12-09T00:00:00Z"},
        {"id": "undated"},
    ]
    config = {"event_array_path": "$.items", "checkpoint": TIMESTAMP_FIELD}
    kept = events_in_window(events, stream_config=config, start=START, end=END)
    assert [event["id"] for event in kept] == ["inside"]
    asked = {**config, "params": {"since": "{{start_ts}}"}}
    assert [e["id"] for e in events_in_window(events, stream_config=asked, start=START, end=END)] == ["inside", "undated"]


def _dated_stream(db: Session) -> int:
    stream = db.get(Stream, _seed_stream_runtime(db)["stream_id"])
    stream.config_json = {
        **stream.config_json,
        "checkpoint": TIMESTAMP_FIELD,
        "deduplication": {"enabled": True, "key_field": "id", "scope": "last_n_hours", "window_hours": 720},
    }
    db.commit()
    return int(stream.id)


def _replay(client: TestClient, stream_id: int) -> dict[str, Any]:  # noqa: F811
    response = client.post(
        "/api/v1/backfill/replay",
        json={"stream_id": stream_id, "start_time": START.isoformat(), "end_time": END.isoformat(), "dry_run": False},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_backfill_reports_why_nothing_was_sent(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, db_session: Session  # noqa: F811
) -> None:
    stream_id = _dated_stream(db_session)
    sender = _FakeWebhookSender()
    items = [{"id": "old", "at": "2026-07-16T00:00:00Z"}, {"id": "new", "at": "2026-12-03T00:00:00Z"}]
    monkeypatch.setattr(
        "app.backfill.worker.StreamRunner",
        lambda: _build_runner(poller=_FakePoller(response={"items": items}), webhook_sender=sender),
    )
    first = _replay(client, stream_id)["delivery_summary_json"]
    assert (first["sent"], first["duplicates"], first["outside_window"]) == (1, 0, 1)

    # The same event after a normal run has processed it: Deduplication drops it, and the result says so.
    _poll(db_session, stream_id, items[1:])
    second = _replay(client, stream_id)["delivery_summary_json"]
    assert (second["status"], second["sent"], second["duplicates"]) == ("no_events", 0, 1)


def test_backfill_refusal_leaves_no_job_and_no_failed_run(client: TestClient, db_session: Session) -> None:  # noqa: F811
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    db_session.commit()
    response = client.post(
        "/api/v1/backfill/replay",
        json={"stream_id": stream_id, "start_time": START.isoformat(), "end_time": END.isoformat()},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["error_code"] == "BACKFILL_WINDOW_UNSUPPORTED"
    assert db_session.scalars(select(DeliveryLog).where(DeliveryLog.stream_id == stream_id)).all() == []


# --- F-1504 -----------------------------------------------------------------


def test_manual_run_of_a_push_source_is_refused_without_a_failure_record(
    client: TestClient, db_session: Session  # noqa: F811
) -> None:
    stream_id = _seed_webhook_stream(db_session, receiver_key="rx-1504")["stream_id"]
    db_session.commit()
    run = client.post(f"/api/v1/runtime/streams/{stream_id}/run-once")
    backfill = client.post(
        "/api/v1/backfill/replay",
        json={"stream_id": stream_id, "start_time": START.isoformat(), "end_time": END.isoformat()},
    )
    for response in (run, backfill):
        assert response.status_code == 400, response.text
        assert response.json()["detail"]["error_code"] == "STREAM_RUN_NOT_APPLICABLE"
        assert "webhook URL" in response.json()["detail"]["message"]
    assert db_session.scalars(select(DeliveryLog).where(DeliveryLog.stream_id == stream_id)).all() == []


# --- F-1505 -----------------------------------------------------------------


def test_the_action_queue_lists_open_violations_only(db_session: Session) -> None:
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    now = datetime.now(timezone.utc)
    open_row = _hold(db_session, stream_id, "$.ssn", created_at=now - timedelta(hours=2))
    for minutes in range(40):
        _hold(db_session, stream_id, "$.ssn", status="discarded", created_at=now - timedelta(minutes=minutes))
    assert len(_held(db_session, stream_id)) == 41
    queue = get_governance_operations_queue(db_session)
    assert [item.violation_id for item in queue.violations] == [f"q-{open_row.id}"]


# --- F-1506 -----------------------------------------------------------------


def test_export_does_not_carry_the_webhook_url_key(client: TestClient, db_session: Session) -> None:  # noqa: F811
    _seed_webhook_stream(db_session, receiver_key="rx-1506-secret-key", auth_mode="no_auth")
    db_session.commit()
    bundle = build_workspace_export(db_session, include_checkpoints=False, include_destinations=True)
    assert "rx-1506-secret-key" not in str(bundle["sources"])

    preview = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "clone"}).json()
    applied = client.post(
        "/api/v1/backup/import/apply",
        json={"bundle": bundle, "mode": "clone", "confirm": True, "preview_token": preview["preview_token"],
              "on_name_conflict": "rename"},
    )
    assert applied.status_code == 200, applied.text
    body = applied.json()
    item = next(entry for entry in body["secrets_to_reenter"] if entry["entity_type"] == "connector")
    assert item["fields"] == ["Webhook URL (new)"]
    assert "new URL" in item["message"]
    imported = db_session.get(Source, body["created"]["source_ids"][0])
    assert len(imported.config_json["receiver_key"]) >= 24
    assert imported.config_json["receiver_key"] != "rx-1506-secret-key"


# --- TLS refusal text -------------------------------------------------------


def test_receiver_refusal_is_plain_text() -> None:
    assert str(TlsPeerRejectedError("receiver rejected the connection")) == "receiver rejected the connection"
