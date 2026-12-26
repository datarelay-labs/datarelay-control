"""Failure policies that pause a Stream or turn a Route off (BFS F-1806, F-1807)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.audit.models import AuditLog
from app.logs.models import DeliveryLog
from app.routes.models import Route
from app.runtime.errors import DestinationSendError
from app.runtime.operational_snapshot_service import build_operational_snapshot
from app.streams.models import Stream
from tests.test_webhook_receiver_ingest import _seed_webhook_stream
from tests.test_webhook_turns import _post, client  # noqa: F401 - fixture

OK_URL = "https://receiver-ok.example.com/events"
DEAD_URL = "https://receiver-dead.example.com/events"


@pytest.fixture
def delivered(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []

    def _send(self: object, events: list[dict[str, Any]], config: dict[str, Any], *args: Any, **kwargs: Any) -> None:
        if "dead" in str(config.get("url")):
            raise DestinationSendError("Connection refused")
        sent.extend((str(config.get("url")), str(event["event_id"])) for event in events)

    monkeypatch.setattr("app.delivery.webhook_sender.WebhookSender.send", _send)
    return sent


def test_a_paused_stream_refuses_posts_until_it_is_started(
    client: TestClient, db_session: Session, delivered: list[tuple[str, str]]  # noqa: F811
) -> None:
    seeded = _seed_webhook_stream(
        db_session,
        receiver_key="rx-pause",
        route_urls=[OK_URL, DEAD_URL],
        failure_policies=["LOG_AND_CONTINUE", "PAUSE_STREAM_ON_FAILURE"],
    )
    stream_id = seeded["stream_id"]
    assert _post(client, "rx-pause", "p1").status_code == 200
    db_session.expire_all()
    assert db_session.get(Stream, stream_id).status == "PAUSED"
    before = list(delivered)

    refused = _post(client, "rx-pause", "p2")
    assert refused.status_code == 409
    assert refused.json()["detail"]["error_code"] == "WEBHOOK_RECEIVER_DISABLED"
    assert "paused" in refused.json()["detail"]["message"]
    assert delivered == before

    db_session.expire_all()
    row = db_session.query(DeliveryLog).filter_by(stream_id=stream_id, stage="webhook_stream_paused").one()
    assert (row.http_status, row.error_code, row.payload_sample) == (409, "WEBHOOK_RECEIVER_DISABLED", {})
    audit = db_session.query(AuditLog).filter_by(action="STREAM_PAUSED", entity_id=stream_id).one()
    assert audit.actor_username == "system"
    assert audit.metadata_json["entity_name"] == db_session.get(Stream, stream_id).name
    problem = next(p for p in build_operational_snapshot(db_session).problems if "paused" in p.title)
    assert problem.stream_id == stream_id
    assert "start the Stream again" in problem.message

    stream = db_session.get(Stream, stream_id)
    stream.status = "RUNNING"
    db_session.query(Route).filter_by(stream_id=stream_id, failure_policy="PAUSE_STREAM_ON_FAILURE").update(
        {"failure_policy": "LOG_AND_CONTINUE"}
    )
    db_session.commit()
    assert _post(client, "rx-pause", "p3").status_code == 200
    assert (OK_URL, "p3") in delivered


def test_a_wrong_secret_does_not_learn_that_the_stream_is_paused(
    client: TestClient, db_session: Session, delivered: list[tuple[str, str]]  # noqa: F811
) -> None:
    stream_id = _seed_webhook_stream(db_session, receiver_key="rx-pause-auth")["stream_id"]
    db_session.get(Stream, stream_id).status = "PAUSED"
    db_session.commit()
    answer = client.post("/api/v1/ingest/webhook/rx-pause-auth", json={"id": 1}, headers={"X-GDC-Webhook-Secret": "no"})
    assert answer.status_code == 401


def test_a_route_that_is_turned_off_automatically_says_so(
    client: TestClient, db_session: Session, delivered: list[tuple[str, str]]  # noqa: F811
) -> None:
    seeded = _seed_webhook_stream(
        db_session,
        receiver_key="rx-disable",
        route_urls=[OK_URL, DEAD_URL],
        failure_policies=["LOG_AND_CONTINUE", "DISABLE_ROUTE_ON_FAILURE"],
    )
    assert _post(client, "rx-disable", "d1").status_code == 200
    db_session.expire_all()
    route = (
        db_session.query(Route)
        .filter_by(stream_id=seeded["stream_id"], failure_policy="DISABLE_ROUTE_ON_FAILURE")
        .one()
    )
    assert route.enabled is False
    assert route.disable_reason == "Turned off by its failure policy after a failed delivery: Connection refused"
    audit = db_session.query(AuditLog).filter_by(action="ROUTE_DISABLED", entity_id=route.id).one()
    assert audit.actor_username == "system"
    assert audit.metadata_json["entity_name"] == db_session.get(Stream, route.stream_id).name
    assert audit.metadata_json["failure_policy"] == "DISABLE_ROUTE_ON_FAILURE"
    problem = next(p for p in build_operational_snapshot(db_session).problems if "turned off" in p.title)
    assert problem.route_id == route.id
    assert "Connection refused" in problem.message

    enabled = client.put(
        f"/api/v1/routes/{route.id}",
        json={"enabled": True, "expected_updated_at": route.updated_at.isoformat()},
    )
    assert enabled.status_code == 200, enabled.text
    db_session.expire_all()
    assert db_session.get(Route, route.id).disable_reason is None
    assert not [p for p in build_operational_snapshot(db_session).problems if "turned off" in p.title]
