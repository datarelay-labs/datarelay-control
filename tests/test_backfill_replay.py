"""Operational backfill replay: single-request API + StreamRunner integration."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.backfill import service
from app.checkpoints.models import Checkpoint
from app.database import get_db
from app.logs.models import DeliveryLog
from app.main import app
from app.streams.models import Stream
from tests.test_stream_runner_e2e import _seed_stream_runtime as _seed_plain_stream


def _seed_stream_runtime(db: Session, **options: Any) -> dict[str, Any]:
    """An HTTP Stream whose request takes the time window a backfill selects."""

    seeded = _seed_plain_stream(db, **options)
    stream = db.get(Stream, seeded["stream_id"])
    stream.config_json = {**stream.config_json, "params": {"since": "{{start_ts}}", "until": "{{end_ts}}"}}
    db.flush()
    return seeded


@pytest.fixture(autouse=True)
def _reset_coordinator() -> None:
    service.get_coordinator().reset_ephemeral_for_tests()
    yield
    service.get_coordinator().reset_ephemeral_for_tests()


@pytest.fixture
def client(db_session: Session):
    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)


def _checkpoint_value(db: Session, stream_id: int) -> dict:
    row = db.scalars(select(Checkpoint).where(Checkpoint.stream_id == int(stream_id))).first()
    assert row is not None
    return dict(row.checkpoint_value_json or {})


def test_replay_rejects_inverted_window(client: TestClient, db_session: Session) -> None:
    seeded = _seed_stream_runtime(db_session)
    sid = int(seeded["stream_id"])
    now = datetime.now(timezone.utc)
    res = client.post(
        "/api/v1/backfill/replay",
        json={
            "stream_id": sid,
            "start_time": now.isoformat(),
            "end_time": (now - timedelta(days=1)).isoformat(),
            "dry_run": True,
        },
    )
    assert res.status_code == 400


def test_replay_partial_delivery_is_not_completed(monkeypatch: pytest.MonkeyPatch, client: TestClient, db_session: Session) -> None:
    seeded = _seed_stream_runtime(db_session)
    sid = int(seeded["stream_id"])

    def _fake_run(self, stream, db=None):  # noqa: ANN001
        assert stream.persist_checkpoint is False
        assert stream.replay_start is not None
        assert stream.replay_end is not None
        return {
            "outcome": "completed",
            "extracted_event_count": 3,
            "delivered_batch_event_count": 2,
            "skipped_delivery_count": 0,
            "checkpoint_updated": False,
            "dry_run": False,
        }

    monkeypatch.setattr("app.backfill.worker.StreamRunner.run", _fake_run)

    now = datetime.now(timezone.utc)
    start = now - timedelta(days=7)
    res = client.post(
        "/api/v1/backfill/replay",
        json={
            "stream_id": sid,
            "start_time": start.isoformat(),
            "end_time": now.isoformat(),
            "dry_run": False,
        },
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["status"] == "FAILED"
    assert body["failed_at"] and not body["completed_at"]
    assert body["error_summary"]
    summ = body.get("delivery_summary_json") or {}
    assert summ.get("sent") == 2
    assert summ.get("failed") == 1


def test_replay_preserves_stream_checkpoint(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, db_session: Session
) -> None:
    seeded = _seed_stream_runtime(db_session)
    sid = int(seeded["stream_id"])
    before = _checkpoint_value(db_session, sid)

    monkeypatch.setattr(
        "app.backfill.worker.StreamRunner.run",
        lambda self, stream, db=None: {  # noqa: ANN001
            "outcome": "completed",
            "extracted_event_count": 2,
            "delivered_batch_event_count": 2,
            "skipped_delivery_count": 0,
            "checkpoint_updated": False,
        },
    )

    now = datetime.now(timezone.utc)
    res = client.post(
        "/api/v1/backfill/replay",
        json={
            "stream_id": sid,
            "start_time": (now - timedelta(days=1)).isoformat(),
            "end_time": now.isoformat(),
        },
    )
    assert res.status_code == 201, res.text
    db_session.expire_all()
    after = _checkpoint_value(db_session, sid)
    assert after == before


def test_replay_dry_run_inserts_no_delivery_logs(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, db_session: Session
) -> None:
    seeded = _seed_stream_runtime(db_session)
    sid = int(seeded["stream_id"])
    before = db_session.query(DeliveryLog).filter(DeliveryLog.stream_id == sid).count()

    def _fake_run(self, stream, db=None):  # noqa: ANN001
        assert stream.persist_checkpoint is False
        assert stream.dry_run is True
        return {
            "outcome": "completed",
            "extracted_event_count": 0,
            "delivered_batch_event_count": 0,
            "skipped_delivery_count": 0,
            "checkpoint_updated": False,
            "dry_run": True,
        }

    monkeypatch.setattr("app.backfill.worker.StreamRunner.run", _fake_run)
    now = datetime.now(timezone.utc)
    res = client.post(
        "/api/v1/backfill/replay",
        json={
            "stream_id": sid,
            "start_time": (now - timedelta(hours=1)).isoformat(),
            "end_time": now.isoformat(),
            "dry_run": True,
        },
    )
    assert res.status_code == 201, res.text
    db_session.expire_all()
    after = db_session.query(DeliveryLog).filter(DeliveryLog.stream_id == sid).count()
    assert after == before


def test_replay_stream_runner_context_preserves_multi_route_fanout(
    monkeypatch: pytest.MonkeyPatch, client: TestClient, db_session: Session
) -> None:
    seeded = _seed_stream_runtime(
        db_session,
        failure_policies=["LOG_AND_CONTINUE", "LOG_AND_CONTINUE"],
    )
    sid = int(seeded["stream_id"])
    captured: dict[str, int] = {}

    def _fake_run(self, stream, db=None):  # noqa: ANN001
        captured["route_count"] = len(stream.routes)
        return {
            "outcome": "completed",
            "extracted_event_count": 2,
            "delivered_batch_event_count": 2,
            "skipped_delivery_count": 0,
            "checkpoint_updated": False,
        }

    monkeypatch.setattr("app.backfill.worker.StreamRunner.run", _fake_run)
    now = datetime.now(timezone.utc)
    res = client.post(
        "/api/v1/backfill/replay",
        json={
            "stream_id": sid,
            "start_time": (now - timedelta(days=1)).isoformat(),
            "end_time": now.isoformat(),
            "dry_run": True,
        },
    )
    assert res.status_code == 201, res.text
    assert captured.get("route_count") == 2


@pytest.mark.parametrize("case", ["success", "source_failure", "pause_policy", "disable_policy", "log_continue", "mixed", "source_limit", "destination_limit", "empty", "dry_run"])
def test_replay_execution_isolates_live_runtime(monkeypatch, client, db_session, case):
    from app.backfill.models import BackfillProgressEvent
    from app.routes.models import Route
    from app.streams.models import Stream
    from tests.test_stream_runner_e2e import _FakePoller, _FakeWebhookSender, _build_runner, _DenyAllLimiter

    policy = {
        "pause_policy": "PAUSE_STREAM_ON_FAILURE",
        "disable_policy": "DISABLE_ROUTE_ON_FAILURE",
    }.get(case, "LOG_AND_CONTINUE")
    seed = _seed_stream_runtime(db_session, failure_policies=[policy] * (2 if case == "mixed" else 1))
    sid = seed["stream_id"]
    before = _checkpoint_value(db_session, sid)
    stream_status = db_session.get(Stream, sid).status
    route_id = seed["route_ids"][0]
    from app.destinations.models import Destination
    url = db_session.get(Destination, seed["destination_ids"][0]).config_json["url"]
    poller = _FakePoller(response={"items": [] if case == "empty" else [{"id": "historical-1", "message": "fixture"}]},
                         error=RuntimeError("historical source failed") if case == "source_failure" else None)
    sender = _FakeWebhookSender(fail_urls={url} if case in ("pause_policy", "disable_policy", "log_continue", "mixed") else set())
    runner = _build_runner(poller=poller, webhook_sender=sender,
                           source_limiter=_DenyAllLimiter() if case == "source_limit" else None,
                           destination_limiter=_DenyAllLimiter() if case == "destination_limit" else None)
    monkeypatch.setattr("app.backfill.worker.StreamRunner", lambda: runner)
    now = datetime.now(timezone.utc)
    result = client.post("/api/v1/backfill/replay", json={
        "stream_id": sid, "start_time": (now - timedelta(days=1)).isoformat(),
        "end_time": now.isoformat(), "dry_run": case == "dry_run",
    })
    assert result.status_code == 201, result.text
    job = result.json()
    db_session.expire_all()
    assert db_session.get(Stream, sid).status == stream_status
    assert db_session.get(Route, route_id).enabled is True
    assert _checkpoint_value(db_session, sid) == before
    assert db_session.query(DeliveryLog).filter_by(stream_id=sid).count() == 0
    progress = db_session.query(BackfillProgressEvent).filter_by(backfill_job_id=job["id"]).all()
    types = {row.event_type for row in progress}
    assert "run_started" in types
    if case == "source_failure":
        assert job["status"] == "FAILED"
        assert {"run_failed", "job_failed"} <= types
        assert not sender.calls
    elif case in ("pause_policy", "disable_policy", "log_continue", "mixed"):
        assert "route_send_failed" in types
        assert len(sender.calls) == (2 if case == "mixed" else 1)
        assert job["status"] == "FAILED"
        assert job["failed_at"] and not job["completed_at"]
        assert job["error_summary"]
        assert "job_failed" in types and "replay_completed" not in types
        assert job["delivery_summary_json"]["failed_routes"] == 1
        if case == "mixed":
            assert job["delivery_summary_json"]["status"] == "partial_failure"
            assert job["delivery_summary_json"]["successful_routes"] == 1
    elif case in ("source_limit", "destination_limit"):
        assert not sender.calls
        assert job["status"] == "FAILED"
        assert "job_failed" in types and "replay_completed" not in types
    elif case == "empty":
        assert not sender.calls
        assert job["status"] == "COMPLETED"
        assert job["delivery_summary_json"]["status"] == "no_events"
    elif case == "dry_run":
        assert job["status"] == "COMPLETED"
        assert job["delivery_summary_json"]["status"] == "dry_run"
        assert not sender.calls
        assert "run_complete" in types
    else:
        assert len(sender.calls) == 1
        assert {"route_send_success", "run_complete"} <= types
        assert job["status"] == "COMPLETED"
    run_events = [e for e in progress if e.event_type in {"run_started", "run_failed", "run_complete", "route_send_success", "route_send_failed"}]
    assert len({e.progress_json["run_id"] for e in run_events}) == 1
    assert all("replay_events" not in e.progress_json for e in run_events)


@pytest.mark.parametrize("case", ["success", "failure", "rate_limit", "disabled", "duplicate"])
def test_replay_dynamic_route_terminal_outcome(monkeypatch, client, db_session, case):
    from app.backfill.models import BackfillProgressEvent
    from app.destinations.models import Destination
    from app.dynamic_routing.operator_workflow import create_dynamic_route
    from app.mappings.models import Mapping
    from tests.test_stream_runner_e2e import _FakePoller, _FakeWebhookSender, _build_runner

    monkeypatch.setattr("app.config.settings.GDC_SENSITIVE_DETECTION_ENABLED", True)
    seed = _seed_stream_runtime(db_session)
    sid = seed["stream_id"]
    before = _checkpoint_value(db_session, sid)
    base = db_session.get(Destination, seed["destination_ids"][0])
    target = base if case == "duplicate" else Destination(
        name="Replay fixture target", destination_type="WEBHOOK_POST",
        config_json={"url": "https://replay-fixture.example.com/events"},
        rate_limit_json={}, enabled=True,
    )
    if case != "duplicate":
        db_session.add(target)
        db_session.flush()
    create_dynamic_route(db_session, stream_id=sid, name="Replay fixture",
                         enabled=True, condition_json={"sensitivity_class": "secret"},
                         destination_id=target.id)
    if case == "disabled":
        target.enabled = False
    mapping = db_session.query(Mapping).filter_by(stream_id=sid).one()
    mapping.field_mappings_json = {**mapping.field_mappings_json, "api_key": "$.api_key"}
    target_url = target.config_json["url"]
    base_url = base.config_json["url"]
    db_session.commit()

    class Limiter:
        def allow(self, key, rate_limit_json=None):
            return not (case == "rate_limit" and key < 0)

    sender = _FakeWebhookSender(fail_urls={target_url} if case == "failure" else set())
    runner = _build_runner(
        poller=_FakePoller(response={"items": [{"id": "dynamic-fixture",
                                               "api_key": "super-secret-token-value",
                                               "message": "fixture"}]}),
        webhook_sender=sender, destination_limiter=Limiter(),
    )
    monkeypatch.setattr("app.backfill.worker.StreamRunner", lambda: runner)
    now = datetime.now(timezone.utc)
    response = client.post("/api/v1/backfill/replay", json={
        "stream_id": sid, "start_time": (now - timedelta(days=1)).isoformat(),
        "end_time": now.isoformat(), "dry_run": False,
    })
    assert response.status_code == 201, response.text
    job = response.json()
    failed = case in ("failure", "rate_limit", "disabled")
    assert job["status"] == ("FAILED" if failed else "COMPLETED"), job
    assert job["delivery_summary_json"]["dynamic_failures"] == int(failed)
    assert bool(job["failed_at"]) == failed
    urls = [call["config"]["url"] for call in sender.calls]
    assert urls == ([base_url, target_url] if case in ("success", "failure") else [base_url])
    db_session.expire_all()
    assert _checkpoint_value(db_session, sid) == before
    assert db_session.query(DeliveryLog).filter_by(stream_id=sid).count() == 0
    types = {row.event_type for row in db_session.query(BackfillProgressEvent).filter_by(backfill_job_id=job["id"])}
    assert ("job_failed" if failed else "replay_completed") in types
    assert ("replay_completed" if failed else "job_failed") not in types


@pytest.mark.parametrize("behavior", ["block", "quarantine", "require_review"])
@pytest.mark.parametrize("mixed", [False, True])
def test_replay_policy_withheld_route_terminal_outcome(monkeypatch, client, db_session, behavior, mixed):
    from app.backfill.models import BackfillProgressEvent
    from app.destinations.models import Destination
    from app.streams.models import Stream
    from tests.test_stream_runner_e2e import _FakePoller, _FakeWebhookSender, _build_runner

    seed = _seed_stream_runtime(db_session, failure_policies=["LOG_AND_CONTINUE"] * (2 if mixed else 1))
    sid = seed["stream_id"]
    before = _checkpoint_value(db_session, sid)
    stream = db_session.get(Stream, sid)
    stream.config_json = {**stream.config_json, "governance": {"route_overrides": [
        {"route_id": seed["route_ids"][0], "enabled": True, "delivery_behavior": behavior}
    ]}}
    db_session.commit()
    sender = _FakeWebhookSender()
    runner = _build_runner(poller=_FakePoller(response={"items": [{"id": "policy-fixture", "message": "fixture"}]}),
                           webhook_sender=sender)
    monkeypatch.setattr("app.backfill.worker.StreamRunner", lambda: runner)
    now = datetime.now(timezone.utc)
    response = client.post("/api/v1/backfill/replay", json={
        "stream_id": sid, "start_time": (now - timedelta(days=1)).isoformat(),
        "end_time": now.isoformat(), "dry_run": False,
    })
    assert response.status_code == 201, response.text
    job = response.json()
    assert job["status"] == "FAILED", job
    summary = job["delivery_summary_json"]
    assert summary["withheld_routes"] == 1
    assert summary["failed_routes"] == 0
    # F-1606: the hold is named; no Destination refused anything.
    assert summary["failed"] == 0
    assert "A policy kept the events back on 1 Route(s)" in job["error_summary"]
    assert summary["status"] == ("partial_failure" if mixed else "failed")
    expected = [db_session.get(Destination, seed["destination_ids"][1]).config_json["url"]] if mixed else []
    assert [call["config"]["url"] for call in sender.calls] == expected
    db_session.expire_all()
    assert _checkpoint_value(db_session, sid) == before
    assert db_session.query(DeliveryLog).filter_by(stream_id=sid).count() == 0
    types = {row.event_type for row in db_session.query(BackfillProgressEvent).filter_by(backfill_job_id=job["id"])}
    assert "job_failed" in types and "replay_completed" not in types
    from app.quarantine.models import StreamQuarantineEvent
    quarantines = db_session.query(StreamQuarantineEvent).filter_by(stream_id=sid).all()
    if behavior == "quarantine":
        assert len(quarantines) == 1
        row = quarantines[0]
        assert row.route_id == seed["route_ids"][0]
        assert row.metadata_json["backfill_job_id"] == job["id"]
        progress = db_session.query(BackfillProgressEvent).filter_by(
            backfill_job_id=job["id"], event_type="quarantine_event_created"
        ).one()
        assert progress.progress_json["quarantine_event_id"] == row.id
        assert progress.progress_json["run_id"] == row.metadata_json["run_id"]
        assert progress.progress_json["route_id"] == row.route_id
        assert progress.progress_json["event_count"] == 1
    else:
        assert not quarantines
