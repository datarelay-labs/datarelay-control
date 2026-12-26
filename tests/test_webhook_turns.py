"""Webhook posts that arrive while their Stream is processing (BFS F-1602)."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.database import get_db
from app.logs.models import DeliveryLog
from app.main import app
from app.runners import webhook_turns
from app.runners.stream_runner import StreamRunner
from app.streams.models import Stream
from tests.test_webhook_receiver_ingest import _seed_webhook_stream

HEADERS = {"X-GDC-Webhook-Secret": "secret-1"}


@pytest.fixture
def client(db_session: Session) -> Iterator[TestClient]:
    # One session per request, as in production: these tests post from several threads.
    factory = sessionmaker(bind=db_session.get_bind(), autocommit=False, autoflush=False)

    def _db() -> Iterator[Session]:
        with factory() as db:
            yield db

    app.dependency_overrides[get_db] = _db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture
def delivered(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    ids: list[str] = []
    active = threading.Lock()

    def _send(self: object, events: list[dict[str, Any]], config: dict[str, Any], *args: Any, **kwargs: Any) -> None:
        assert active.acquire(blocking=False), "two runs of one Stream overlapped"
        try:
            time.sleep(0.05)
            ids.extend(str(event["event_id"]) for event in events)
        finally:
            active.release()

    monkeypatch.setattr("app.delivery.webhook_sender.WebhookSender.send", _send)
    return ids


def _post(client: TestClient, key: str, event_id: str) -> Any:
    return client.post(f"/api/v1/ingest/webhook/{key}", json={"id": event_id, "message": "m"}, headers=HEADERS)


def test_posts_that_arrive_together_are_all_delivered(
    client: TestClient, db_session: Session, delivered: list[str]
) -> None:
    _seed_webhook_stream(db_session, receiver_key="rx-turns")

    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(lambda i: _post(client, "rx-turns", f"e{i}"), range(8)))

    assert [answer.status_code for answer in answers] == [200] * 8
    assert sorted(delivered) == [f"e{i}" for i in range(8)]
    assert webhook_turns.waiting_posts() == 0
    assert webhook_turns._queues == {}


def test_a_post_that_waits_too_long_is_told_to_retry_and_the_operator_sees_it(
    client: TestClient, db_session: Session, delivered: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    stream_id = _seed_webhook_stream(db_session, receiver_key="rx-busy")["stream_id"]
    monkeypatch.setattr(webhook_turns, "MAX_WAIT_SECONDS", 0.2)
    run = StreamRunner._get_lock(stream_id)
    run.acquire()
    try:
        answer = _post(client, "rx-busy", "late")
    finally:
        run.release()

    assert answer.status_code == 503
    assert answer.headers["Retry-After"] == "5"
    assert answer.json()["detail"]["error_code"] == "RUN_ALREADY_ACTIVE"
    assert "Send it again" in answer.json()["detail"]["message"]
    assert delivered == []
    db_session.expire_all()
    row = db_session.query(DeliveryLog).filter(DeliveryLog.stream_id == stream_id).one()
    assert (row.stage, row.level, row.http_status) == ("webhook_stream_busy", "WARN", 503)

    assert _post(client, "rx-busy", "again").status_code == 200
    assert delivered == ["again"]


def test_a_post_waits_for_a_run_that_was_started_elsewhere(
    client: TestClient, db_session: Session, delivered: list[str]
) -> None:
    stream_id = _seed_webhook_stream(db_session, receiver_key="rx-wait")["stream_id"]
    run = StreamRunner._get_lock(stream_id)
    run.acquire()
    timer = threading.Timer(0.3, run.release)
    timer.start()

    assert _post(client, "rx-wait", "e1").status_code == 200
    assert delivered == ["e1"]


def test_a_stream_that_is_stopped_during_the_wait_takes_no_payload(
    client: TestClient, db_session: Session, delivered: list[str]
) -> None:
    stream_id = _seed_webhook_stream(db_session, receiver_key="rx-stop")["stream_id"]
    run = StreamRunner._get_lock(stream_id)
    run.acquire()

    def _stop() -> None:
        with sessionmaker(bind=db_session.get_bind())() as db:
            db.query(Stream).filter(Stream.id == stream_id).update({"enabled": False})
            db.commit()
        run.release()

    threading.Timer(0.3, _stop).start()
    answer = _post(client, "rx-stop", "e1")

    assert answer.status_code == 409
    assert answer.json()["detail"]["error_code"] == "WEBHOOK_RECEIVER_DISABLED"
    assert delivered == []


def test_only_a_limited_number_of_posts_may_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(webhook_turns, "MAX_WAITING_POSTS", 1)
    with webhook_turns.turn(1, busy=lambda _: False):
        with pytest.raises(webhook_turns.NoTurn):
            with webhook_turns.turn(2, busy=lambda _: False):
                pass
    assert webhook_turns.waiting_posts() == 0
