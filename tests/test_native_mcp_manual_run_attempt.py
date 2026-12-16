"""Private DB qualification of reserved Runtime IDs and outcome evidence."""
from dataclasses import replace
from uuid import uuid4
from unittest.mock import patch

import pytest
from sqlalchemy.orm import sessionmaker

from app.audit.models import AuditLog
from app.destinations.models import Destination
from app.checkpoints.route_delivery_state import strip_route_delivery_state
from app.runners.stream_loader import load_stream_context
from app.runners.stream_runner import StreamRunner
from app.runtime.manual_run_attempt import (
    ManualRunAttempt, ManualRunRejected, RESERVED, read_manual_run_evidence,
)
from app.streams.models import Stream
from tests.test_native_mcp_topology_transaction import fixture_request
from tests.test_stream_runner_e2e import (
    _seed_stream_runtime, _checkpoint_value, _delivery_logs,
    _FakePoller, _FakeWebhookSender, _build_runner,
)


def setup_attempt(db):
    seed = _seed_stream_runtime(db, failure_policies=[
        "LOG_AND_CONTINUE", "PAUSE_STREAM_ON_FAILURE"])
    sid = seed["stream_id"]
    stream = db.get(Stream, sid)
    stream.enabled, stream.status = False, "STOPPED"
    db.commit()
    factory = sessionmaker(bind=db.get_bind(), autoflush=False)
    attempt = ManualRunAttempt(sid, str(uuid4()), "a" * 64, fixture_request())
    return seed, factory, attempt


def execute(db, attempt, runner):
    return runner.run({"id": attempt.stream_id}, db=db,
        context_loader=lambda: load_stream_context(db, attempt.stream_id,
                                                   require_enabled_stream=False),
        manual_attempt=attempt)


def evidence(factory, attempt):
    with factory() as db:
        return read_manual_run_evidence(db, attempt)


@pytest.mark.parametrize("failure", [False, True])
def test_run_id_and_checkpoint_bound(db_session, failure):
    seed, factory, attempt = setup_attempt(db_session)
    sid = attempt.stream_id
    before = _checkpoint_value(db_session, sid)
    sender = _FakeWebhookSender(fail_urls={db_session.get(Destination, seed["destination_ids"][1]).config_json["url"]} if failure else set())
    poller = _FakePoller(response={"items": [
        {"id": "evt-reserved-1", "message": "first", "vendor": "Fixture"}]})
    runner = _build_runner(poller=poller, webhook_sender=sender)
    original = poller.fetch
    def fetch(*args, **kwargs):
        with factory() as db:
            assert db.query(AuditLog).filter(AuditLog.action == RESERVED).count() == 1
        observed = evidence(factory, attempt)
        assert observed.state == "OUTCOME_UNCONFIRMED" and observed.started
        return original(*args, **kwargs)
    poller.fetch = fetch
    assert evidence(factory, attempt).state == "NOT_RECORDED"
    summary = execute(db_session, attempt, runner)
    assert summary["run_id"] == attempt.run_id
    assert len(poller.calls) == 1
    observed = evidence(factory, replace(attempt, request=fixture_request()))
    assert observed.state == "RUNTIME_COMPLETED" and not observed.receiver_confirmed
    assert observed.checkpoint_updated is (not failure)
    assert observed.failed_events is not None
    db_session.expire_all()
    if failure:
        assert strip_route_delivery_state(_checkpoint_value(db_session, sid)) == before
    else:
        assert _checkpoint_value(db_session, sid)["last_success_event"]["event_id"] == "evt-reserved-1"
    assert {r.run_id for r in _delivery_logs(db_session, sid)} == {attempt.run_id}
    recreated = _build_runner(poller=poller, webhook_sender=sender)
    calls = len(sender.calls)
    with pytest.raises(ManualRunRejected, match="ATTEMPT_ALREADY_USED"):
        execute(db_session, replace(attempt, request=fixture_request()), recreated)
    assert len(sender.calls) == calls and len(poller.calls) == 1
    assert not StreamRunner.is_lock_held(sid)


def test_uncommitted_completion_remains_uncertain(db_session):
    _, factory, attempt = setup_attempt(db_session)
    poller = _FakePoller(response={"items": [
        {"id": "evt-uncertain", "message": "sent", "vendor": "Fixture"}]})
    sender = _FakeWebhookSender()
    runner = _build_runner(poller=poller, webhook_sender=sender)
    before = _checkpoint_value(db_session, attempt.stream_id)
    with patch.object(runner, "_flush_pending_writes", side_effect=RuntimeError("fixture commit failure")):
        with pytest.raises(RuntimeError, match="fixture commit failure"):
            execute(db_session, attempt, runner)
    assert sender.calls
    recreated = replace(attempt, request=fixture_request())
    assert evidence(factory, recreated).state == "OUTCOME_UNCONFIRMED"
    db_session.expire_all()
    assert _checkpoint_value(db_session, attempt.stream_id) == before
    with pytest.raises(ManualRunRejected, match="ATTEMPT_ALREADY_USED"):
        execute(db_session, recreated, _build_runner(poller=poller, webhook_sender=sender))
    assert len(poller.calls) == 1
    assert not StreamRunner.is_lock_held(attempt.stream_id)
    with pytest.raises(ManualRunRejected, match="CONTEXT_MISMATCH"):
        evidence(factory, replace(attempt, review_fingerprint="b" * 64))


def test_rejected_loader_does_not_reserve(db_session):
    _, factory, attempt = setup_attempt(db_session)
    def reject():
        raise ValueError("stale reviewed configuration")
    with pytest.raises(ValueError, match="stale reviewed configuration"):
        StreamRunner().run({"id": attempt.stream_id}, context_loader=reject,
                           manual_attempt=attempt)
    assert evidence(factory, attempt).state == "NOT_RECORDED"
    assert not StreamRunner.is_lock_held(attempt.stream_id)


def test_abrupt_process_exit_cannot_replay_reserved_attempt(db_session):
    import subprocess
    import sys

    _, factory, attempt = setup_attempt(db_session)
    before = _checkpoint_value(db_session, attempt.stream_id)
    # The child uses the same private PostgreSQL fixture and actual runner
    # admission, then terminates after the fake sender was invoked. No network
    # target is used by this crash fixture.
    child = """
import os
import sys
from app.database import SessionLocal
from app.runners.stream_loader import load_stream_context
from app.runtime.manual_run_attempt import ManualRunAttempt
from tests.test_native_mcp_topology_transaction import fixture_request
from tests.test_stream_runner_e2e import _FakePoller, _FakeWebhookSender, _build_runner

class CrashSender(_FakeWebhookSender):
    def send(self, *args, **kwargs):
        super().send(*args, **kwargs)
        os._exit(73)

sid, run_id, digest = int(sys.argv[1]), sys.argv[2], sys.argv[3]
attempt = ManualRunAttempt(sid, run_id, digest, fixture_request())
poller = _FakePoller(response={"items":[{"id":"evt-crash","message":"fixture","vendor":"Fixture"}]})
runner = _build_runner(poller=poller, webhook_sender=CrashSender())
with SessionLocal() as db:
    runner.run({"id":sid}, db=db, context_loader=lambda:load_stream_context(
        db,sid,require_enabled_stream=False), manual_attempt=attempt)
raise SystemExit(1)
"""
    db_session.rollback()
    result = subprocess.run([sys.executable, "-c", child, str(attempt.stream_id),
                            attempt.run_id, attempt.review_fingerprint],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 73, result.stderr
    observed = evidence(factory, attempt)
    assert observed.state == "OUTCOME_UNCONFIRMED" and observed.started
    assert not StreamRunner.is_lock_held(attempt.stream_id)
    db_session.expire_all()
    assert _checkpoint_value(db_session, attempt.stream_id) == before
    poller, sender = _FakePoller(), _FakeWebhookSender()
    with pytest.raises(ManualRunRejected, match="ATTEMPT_ALREADY_USED"):
        execute(db_session, replace(attempt, request=fixture_request()),
                _build_runner(poller=poller, webhook_sender=sender))
    assert not poller.calls and not sender.calls


def test_failed_lifecycle_is_not_a_safe_retry(db_session):
    _, factory, attempt = setup_attempt(db_session)
    poller = _FakePoller(error=RuntimeError("fixture source failure"))
    sender = _FakeWebhookSender()
    with pytest.raises(Exception):
        execute(db_session, attempt, _build_runner(poller=poller, webhook_sender=sender))
    observed = evidence(factory, attempt)
    assert observed.state == "OUTCOME_UNCONFIRMED" and observed.started
    assert observed.failure_recorded and not observed.receiver_confirmed
    assert observed.checkpoint_updated is None and not sender.calls
    with pytest.raises(ManualRunRejected, match="ATTEMPT_ALREADY_USED"):
        execute(db_session, replace(attempt, request=fixture_request()),
                _build_runner(poller=poller, webhook_sender=sender))
    assert len(poller.calls) == 1
    other = fixture_request()
    from app.auth.role_guard import AuthContext
    other.state.auth = AuthContext(username="different-operator", role="OPERATOR",
                                   source="dev_header", user_id=124)
    with pytest.raises(ManualRunRejected, match="CONTEXT_MISMATCH"):
        evidence(factory, replace(attempt, request=other))
