"""F-200 / F-193 / F-201: admin and settings audit rows name the acting user; no look-alike usernames."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.audit.models import AuditLog
from app.auth.login_throttle import reset_login_throttle_for_tests
from app.auth.security import get_password_hash
from app.database import get_db
from app.main import app
from app.platform_admin.models import PlatformUser
from app.streams.models import Stream

PASSWORD = "ExamplePassword9!"
ADMIN = "acting-admin"


@pytest.fixture
def admin_client(db_session: Session):
    reset_login_throttle_for_tests()

    def override():
        yield db_session

    app.dependency_overrides[get_db] = override
    db_session.add(
        PlatformUser(
            username=ADMIN,
            password_hash=get_password_hash(PASSWORD),
            role="ADMINISTRATOR",
            status="ACTIVE",
            token_version=1,
        )
    )
    db_session.commit()
    with TestClient(app) as client:
        login = client.post("/api/v1/auth/login", json={"username": ADMIN, "password": PASSWORD})
        assert login.status_code == 200, login.text
        client.headers.update({"Authorization": "Bearer " + login.json()["access_token"]})
        yield client
    app.dependency_overrides.pop(get_db, None)
    reset_login_throttle_for_tests()


def _rows(db: Session, action: str) -> list[AuditLog]:
    db.expire_all()
    return db.query(AuditLog).filter(AuditLog.action == action).all()


def test_user_created_is_attributed_to_the_acting_admin(admin_client: TestClient, db_session: Session) -> None:
    resp = admin_client.post(
        "/api/v1/admin/users", json={"username": "new-user-1", "password": PASSWORD, "role": "VIEWER"}
    )
    assert resp.status_code == 201, resp.text
    rows = _rows(db_session, "USER_CREATED")
    assert len(rows) == 1
    assert rows[0].actor_username == ADMIN
    assert rows[0].metadata_json.get("entity_name") == "new-user-1"


def test_display_settings_update_is_attributed_to_the_acting_admin(
    admin_client: TestClient, db_session: Session
) -> None:
    resp = admin_client.put("/api/v1/admin/display-settings", json={"default_timezone": "Asia/Seoul"})
    assert resp.status_code == 200, resp.text
    rows = _rows(db_session, "DISPLAY_SETTINGS_UPDATED")
    assert rows and rows[-1].actor_username == ADMIN


def test_user_update_and_delete_are_attributed_to_the_acting_admin(
    admin_client: TestClient, db_session: Session
) -> None:
    created = admin_client.post(
        "/api/v1/admin/users", json={"username": "temp-user-2", "password": PASSWORD, "role": "VIEWER"}
    ).json()
    patched = admin_client.patch(f"/api/v1/admin/users/{created['id']}", json={"role": "OPERATOR"})
    assert patched.status_code == 200, patched.text
    deleted = admin_client.delete(f"/api/v1/admin/users/{created['id']}")
    assert deleted.status_code in (200, 204), deleted.text
    assert [r.actor_username for r in _rows(db_session, "USER_UPDATED")] == [ADMIN]
    assert [r.actor_username for r in _rows(db_session, "USER_DELETED")] == [ADMIN]


def test_case_insensitive_duplicate_username_is_rejected(admin_client: TestClient, db_session: Session) -> None:
    first = admin_client.post(
        "/api/v1/admin/users", json={"username": "Alice", "password": PASSWORD, "role": "VIEWER"}
    )
    assert first.status_code == 201, first.text
    for variant in ("alice", "ALICE", "aLiCe"):
        dup = admin_client.post(
            "/api/v1/admin/users", json={"username": variant, "password": PASSWORD, "role": "VIEWER"}
        )
        assert dup.status_code == 409, variant
        assert dup.json()["detail"]["error_code"] == "USER_USERNAME_TAKEN"
    assert db_session.query(PlatformUser).filter(PlatformUser.username.ilike("alice")).count() == 1


def test_backfill_registration_and_cancellation_audit_actor(admin_client, db_session):
    from tests.test_stream_runner_e2e import _seed_stream_runtime
    sid = _seed_stream_runtime(db_session)["stream_id"]
    response = admin_client.post("/api/v1/backfill/jobs", json={
        "stream_id": sid, "backfill_mode": "INITIAL_FILL", "requested_by": "not-the-actor",
    })
    assert response.status_code == 201, response.text
    job = response.json()
    assert job["requested_by"] == ADMIN
    cancelled = admin_client.post(f"/api/v1/backfill/jobs/{job['id']}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    for action in ("BACKFILL_JOB_CREATED", "BACKFILL_JOB_CANCEL_REQUESTED"):
        rows = _rows(db_session, action)
        assert len(rows) == 1
        assert rows[0].actor_username == ADMIN
        assert rows[0].entity_id == job["id"]
        assert rows[0].metadata_json["stream_id"] == sid


def test_backfill_replay_audit_actor(admin_client, db_session, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from tests.test_stream_runner_e2e import _seed_stream_runtime
    sid = _seed_stream_runtime(db_session)["stream_id"]
    stream = db_session.get(Stream, sid)
    stream.config_json = {**stream.config_json, "params": {"since": "{{start_ts}}", "until": "{{end_ts}}"}}
    db_session.commit()
    monkeypatch.setattr("app.backfill.worker.StreamRunner.run", lambda *args, **kwargs: {
        "outcome": "no_events", "extracted_event_count": 0, "delivered_batch_event_count": 0,
    })
    now = datetime.now(timezone.utc)
    response = admin_client.post("/api/v1/backfill/replay", json={
        "stream_id": sid, "start_time": (now-timedelta(days=1)).isoformat(),
        "end_time": now.isoformat(), "requested_by": "not-the-actor", "dry_run": True,
    })
    assert response.status_code == 201, response.text
    job = response.json()
    assert job["requested_by"] == ADMIN
    for action in ("BACKFILL_JOB_CREATED", "BACKFILL_JOB_STARTED"):
        rows = _rows(db_session, action)
        assert len(rows) == 1
        assert rows[0].actor_username == ADMIN
        assert rows[0].entity_id == job["id"]
        assert rows[0].metadata_json["dry_run"] is True


def test_notification_configuration_audit_omits_values(admin_client, db_session):
    response = admin_client.put("/api/v1/governance/notifications/config", json={
        "email_enabled": True, "email_recipients": ["fixture@example.com"],
    })
    assert response.status_code == 200, response.text
    rows = _rows(db_session, "GOVERNANCE_NOTIFICATION_CONFIG_UPDATED")
    assert len(rows) == 1
    assert rows[0].actor_username == ADMIN
    assert "fixture@example.com" not in str(rows[0].metadata_json)
    assert "email_recipients" in rows[0].metadata_json["changed_fields"]



@pytest.mark.parametrize("entrypoint", ["single", "bulk", "runtime", "quarantine"])
@pytest.mark.parametrize("fails", [False, True])
def test_replay_execution_audit_actor(admin_client, db_session, monkeypatch, entrypoint, fails):
    from app.governance_audit.service import get_governance_audit_detail
    from app.replay.models import DELIVERY_ATTEMPT_CONTEXT_KEY
    from tests.test_governance_replay_m20_1 import _create_replay_event, _create_quarantine
    from tests.test_stream_runner_e2e import _seed_stream_runtime

    seed = _seed_stream_runtime(db_session)
    sid = seed["stream_id"]
    q = _create_quarantine(db_session, stream_id=sid) if entrypoint == "quarantine" else None
    if q is not None:
        q.released_by = "different-operator"
        db_session.commit()
    replay = _create_replay_event(
        db_session, stream_id=sid, destination_id=seed["destination_ids"][0],
        route_id=seed["route_ids"][0], quarantine_event_id=q.id if q else None,
    )
    replay.delivery_context_json = {**replay.delivery_context_json, "destination_type": "WEBHOOK_POST"}
    db_session.commit()
    rid = int(replay.id)
    sent = []

    def send(self, events, config, **kwargs):
        # Durable start audit exists before the adapter's external side effect.
        started = _rows(db_session, "REPLAY_EVENT_STARTED")
        assert len(started) == 1 and started[0].actor_username == ADMIN
        sent.extend(events)
        if fails:
            raise RuntimeError("fixture delivery failed")

    monkeypatch.setattr("app.replay.service.WebhookSender.send", send)
    if entrypoint == "bulk":
        response = admin_client.post("/api/v1/governance/replay/bulk-execute", json={"ids": [rid]})
        outcome = response.json()["results"][0]["outcome"]
    elif entrypoint == "quarantine":
        response = admin_client.post("/api/v1/governance/quarantine/replay", json={"ids": [q.id]})
        outcome = response.json()["results"][0]["outcome"]
    else:
        path = (f"/api/v1/governance/replay/{rid}/execute" if entrypoint == "single"
                else f"/api/v1/runtime/replay-events/{rid}/replay")
        response = admin_client.post(path)
        outcome = response.json().get("outcome")
    assert response.status_code == 200, response.text
    assert outcome == ("failed" if fails else "replayed"), response.text
    assert len(sent) == 1
    for action in ("REPLAY_EVENT_STARTED", "REPLAY_EVENT_EXECUTE"):
        rows = _rows(db_session, action)
        assert len(rows) == 1
        assert rows[0].actor_username == ADMIN
        assert rows[0].entity_id == rid
    assert _rows(db_session, "REPLAY_EVENT_EXECUTE")[0].result == ("failure" if fails else "success")
    db_session.refresh(replay)
    assert replay.delivery_context_json[DELIVERY_ATTEMPT_CONTEXT_KEY]["actor_username"] == ADMIN
    detail = get_governance_audit_detail(db_session, f"r-{rid}")
    steps = [s for s in detail.timeline if s.event_type in ("REPLAY_STARTED", "REPLAY_COMPLETED", "REPLAY_FAILED")]
    assert {s.event_type for s in steps} == {"REPLAY_STARTED", "REPLAY_FAILED" if fails else "REPLAY_COMPLETED"}
    assert all(s.actor == ADMIN for s in steps)


def test_sensitive_finding_and_protection_audit_actor(admin_client, db_session):
    from app.sensitive_detection.models import StreamSensitiveFinding
    from tests.test_stream_runner_e2e import _seed_stream_runtime
    sid = _seed_stream_runtime(db_session)["stream_id"]
    finding = StreamSensitiveFinding(
        stream_id=sid, field_path="$.email", sensitivity_class="pii",
        detection_method="field_name", status="open", confirm_run_count=100,
        finding_json={"example": "fixture@example.com"},
    )
    db_session.add(finding)
    db_session.commit()
    fid = finding.id
    prefix = f"/api/v1/runtime/streams/{sid}"
    response = admin_client.post(f"{prefix}/sensitive-findings/{fid}/acknowledge",
                                 json={"note": "private fixture note"})
    assert response.status_code == 200, response.text
    response = admin_client.post(f"{prefix}/protection-rules", json={
        "field_path": "$.email", "sensitivity_class": "pii", "protection_mode": "partial_mask",
        "source_finding_id": fid, "enabled": True,
    })
    assert response.status_code == 200, response.text
    rid = response.json()["rule"]["id"]
    assert response.json()["unprotected_routes"] == []
    response = admin_client.patch(f"{prefix}/protection-rules/{rid}", json={"enabled": False})
    assert response.status_code == 200, response.text
    for action, entity_id in (("SENSITIVE_FINDING_ACKNOWLEDGED", fid),
                              ("PROTECTION_RULE_CREATED", rid), ("PROTECTION_RULE_UPDATED", rid)):
        rows = _rows(db_session, action)
        assert len(rows) == 1
        assert rows[0].actor_username == ADMIN and rows[0].entity_id == entity_id
        assert rows[0].metadata_json["stream_id"] == sid
        assert "fixture@example.com" not in str(rows[0].metadata_json)
        assert "private fixture note" not in str(rows[0].metadata_json)


def test_stream_governance_override_audit_actor(admin_client, db_session):
    from tests.test_stream_runner_e2e import _seed_stream_runtime
    from app.streams.models import Stream
    seed = _seed_stream_runtime(db_session)
    sid, rid = seed["stream_id"], seed["route_ids"][0]
    revision = db_session.get(Stream, sid).updated_at.isoformat()
    response = admin_client.put(f"/api/v1/runtime/streams/{sid}/governance", json={
        "expected_updated_at": revision, "enabled": True, "rules": [],
        "route_overrides": [{"route_id": rid, "enabled": True, "delivery_behavior": "quarantine"}],
    })
    assert response.status_code == 200, response.text
    rows = _rows(db_session, "STREAM_GOVERNANCE_UPDATED")
    assert len(rows) == 1 and rows[0].actor_username == ADMIN
    assert rows[0].entity_id == sid and rows[0].metadata_json["route_ids"] == [rid]
    stale = admin_client.put(f"/api/v1/runtime/streams/{sid}/governance", json={
        "expected_updated_at": revision, "enabled": True, "rules": [], "route_overrides": [],
    })
    assert stale.status_code == 409, stale.text
    assert len(_rows(db_session, "STREAM_GOVERNANCE_UPDATED")) == 1
