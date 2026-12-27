"""BFS run 27: governance evidence and configuration export."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.audit.models import AuditLog
from app.backup.event_content import checkpoint_without_event
from app.checkpoints.models import Checkpoint
from app.connectors.models import Connector
from app.database import get_db, get_db_read_bounded
from app.governance_policies.models import POLICY_STATUS_ACTIVE, GovernancePolicy, StreamPolicyAssignment
from app.http.shared_request_builder import build_shared_http_request
from app.protection.models import StreamProtectionRule
from app.protection.operator_workflow import patch_protection_rule, resolve_sensitive_finding
from app.protection.wizard_rules import replace_wizard_data_protection_rules
from app.quarantine.models import StreamQuarantineEvent
from app.replay.models import StreamReplayEvent
from app.sensitive_detection.models import StreamSensitiveFinding
from app.sensitive_detection.operator_workflow import acknowledge_sensitive_finding
from app.sources.database_query.sql_builder import _extract_composite
from app.streams.models import Stream
from tests.test_stream_runner_e2e import _seed_stream_runtime

NOW = datetime.now(timezone.utc)
GOV = "/api/v1/governance"


@pytest.fixture
def client(db_session: Session) -> TestClient:
    from app.backup.router import router as backup_router
    from app.governance.router import router

    app = FastAPI()
    app.include_router(router, prefix=GOV)
    app.include_router(backup_router, prefix="/api/v1/backup")

    def _db():
        yield db_session

    app.dependency_overrides[get_db_read_bounded] = _db
    app.dependency_overrides[get_db] = _db
    return TestClient(app)


@pytest.fixture
def seeded(db_session: Session) -> dict[str, Any]:
    return _seed_stream_runtime(db_session)


def _hold(db: Session, stream_id: int, *, status: str = "quarantined", meta: dict | None = None) -> StreamQuarantineEvent:
    row = StreamQuarantineEvent(
        stream_id=stream_id,
        quarantine_reason="policy:drift_quarantine:schema_drift",
        quarantine_source="policy",
        status=status,
        protected_payload_json={"events": [{"id": "held"}]},
        metadata_json=meta or {"event_count": 1},
        created_at=NOW - timedelta(hours=2),
        updated_at=NOW,
        released_at=NOW if status == "released" else None,
    )
    db.add(row)
    db.commit()
    return row


def _job(db: Session, seeded: dict[str, Any], *, status: str, context: dict | None = None) -> StreamReplayEvent:
    row = StreamReplayEvent(
        stream_id=int(seeded["stream_id"]),
        destination_id=int(seeded["destination_ids"][0]),
        route_id=int(seeded["route_ids"][0]),
        delivery_kind="base_route",
        status=status,
        protected_payload_json={"events": [{"id": "other"}]},
        delivery_context_json=context or {"replay_origin": "delivery_failure"},
        event_count=1,
        created_at=NOW - timedelta(hours=1),
        updated_at=NOW,
        last_replay_at=NOW - timedelta(minutes=5) if status == "replayed" else None,
    )
    db.add(row)
    db.commit()
    return row


def test_held_event_is_not_replayed_with_another_events_job(client: TestClient, db_session: Session, seeded) -> None:
    """F-2758"""

    held = _hold(db_session, int(seeded["stream_id"]))
    other = _job(db_session, seeded, status="pending")

    detail = client.get(f"{GOV}/quarantine/{held.id}").json()
    assert detail["replay_available"] is False
    assert "Release" in detail["replay_unavailable_reason"]
    assert detail["related_replay"] == []
    assert client.get(f"{GOV}/violations/q-{held.id}").json()["related_replays"] == []

    body = client.post(f"{GOV}/quarantine/replay", json={"ids": [held.id]}).json()
    assert (body["succeeded"], body["failed"]) == (0, 1)
    db_session.refresh(other)
    assert other.status == "pending"
    assert "quarantine_event_id" not in other.delivery_context_json


def test_released_event_is_listed_as_released(client: TestClient, db_session: Session, seeded) -> None:
    """F-2759: a replayed job of another event does not change the label."""

    held = _hold(db_session, int(seeded["stream_id"]), status="released")
    _job(db_session, seeded, status="replayed")
    rows = client.get(f"{GOV}/quarantine?status=RELEASED").json()["quarantine_events"]
    assert [row["id"] for row in rows] == [held.id]
    assert client.get(f"{GOV}/quarantine?status=REPLAYED").json()["total"] == 0
    assert client.get(f"{GOV}/violations/q-{held.id}").json()["violation"]["status"] == "RELEASED"


@pytest.mark.parametrize("meta", [{"event_count": 1}, {"event_count": 1, "policy_names": ["later policy"]}])
def test_policy_activated_later_is_not_the_cause(client: TestClient, db_session: Session, seeded, meta) -> None:
    """F-2762"""

    held = _hold(db_session, int(seeded["stream_id"]), meta=meta)
    policy = GovernancePolicy(
        name="later policy",
        category="DATA_PROTECTION",
        status=POLICY_STATUS_ACTIVE,
        policy_json={
            "conditions": [{"field": "classification", "operator": "equals", "value": "RESTRICTED"}],
            "actions": [{"type": "quarantine"}],
        },
        version=2,
        activated_at=NOW - timedelta(minutes=1),
    )
    db_session.add(policy)
    db_session.flush()
    db_session.add(StreamPolicyAssignment(stream_id=held.stream_id, policy_id=policy.id, enabled=True))
    db_session.commit()

    expected = meta.get("policy_names", ["Response policy"])[0]
    summary = client.get(f"{GOV}/quarantine/{held.id}").json()["policy_summary"]
    assert (summary["policy_id"], summary["policy_name"], summary["rule_summary"]) == (None, expected, None)
    violation = client.get(f"{GOV}/violations").json()["violations"][0]
    assert (violation["policy_id"], violation["policy_name"]) == (None, expected)
    audit = client.get(f"{GOV}/audit/q-{held.id}").json()
    assert (audit["policy_id"], audit["policy_name"]) == (None, expected)


def test_discarded_replay_job_is_closed_in_the_audit(client: TestClient, db_session: Session, seeded) -> None:
    """F-2760"""

    job = _job(db_session, seeded, status="pending")
    assert client.post(f"{GOV}/replay/{job.id}/discard").json()["outcome"] == "discarded"
    detail = client.get(f"{GOV}/audit/r-{job.id}").json()
    assert (detail["current_status"], detail["outcome"]) == ("DISCARDED", "DISCARDED")
    assert [step["summary"] for step in detail["timeline"]] == ["Replay discarded"]
    feed = client.get(f"{GOV}/audit?event_type=REPLAY_DISCARDED").json()
    assert feed["total"] == 1


def test_deleted_policy_keeps_its_approval_trail(client: TestClient, db_session: Session) -> None:
    """F-2765"""

    created = client.post(
        f"{GOV}/policies",
        json={
            "name": "Trail",
            "category": "DATA_PROTECTION",
            "status": "DRAFT",
            "policy_json": {
                "conditions": [{"field": "classification", "operator": "equals", "value": "RESTRICTED"}],
                "actions": [{"type": "quarantine"}],
            },
        },
    )
    pid = created.json()["policy"]["id"]
    for action in ("submit", "approve", "activate"):
        response = client.post(f"{GOV}/approvals/{pid}/{action}", json={"allow_self_approval": True})
        assert response.status_code == 200, response.text
    assert client.post(f"{GOV}/policies/{pid}/retire").status_code == 200
    assert client.delete(f"{GOV}/policies/{pid}").status_code == 204

    actions = [
        row.action
        for row in db_session.query(AuditLog)
        .filter(AuditLog.entity_type == "GOVERNANCE_POLICY", AuditLog.entity_id == pid)
        .order_by(AuditLog.id)
    ]
    assert actions == [f"GOVERNANCE_POLICY_{a}" for a in ("CREATE", "SUBMIT", "APPROVE", "ACTIVATE", "RETIRE", "DELETE")]

    detail = client.get(f"{GOV}/audit/p-{pid}").json()
    assert detail["policy_name"] == "Trail"
    assert [s["event_type"] for s in detail["timeline"]] == [
        "SUBMITTED_FOR_REVIEW", "APPROVED", "APPROVAL_ACTIVATED", "POLICY_DELETED",
    ]
    assert client.get(f"{GOV}/audit?event_type=APPROVED").json()["total"] == 1


def test_governance_approver_can_retire(db_session: Session) -> None:
    """F-2764: the route rule and the endpoint agree with specs/080 (Approver: approve, activate, retire)."""

    from app.auth.route_access import evaluate_http_access

    path = "/api/v1/governance/policies/1/retire"
    assert evaluate_http_access(role="GOVERNANCE_APPROVER", method="POST", path=path) is None
    denied = evaluate_http_access(role="GOVERNANCE_OPERATOR", method="POST", path=path)
    assert denied is not None and "Governance Approver" in denied.message


def _finding(db: Session, stream_id: int, *, path: str = "$.email", status: str = "acknowledged") -> StreamSensitiveFinding:
    row = StreamSensitiveFinding(
        stream_id=stream_id,
        field_path=path,
        sensitivity_class="pii",
        detection_method="field_name",
        status=status,
        confirm_run_count=5,
    )
    db.add(row)
    db.commit()
    return row


_RULE = {"field_path": "$.email", "sensitivity_class": "pii", "protection_mode": "hash"}


def _replace(db: Session, stream_id: int, rules: list[dict]) -> None:
    replace_wizard_data_protection_rules(
        db, stream_id=stream_id, protection_rules=rules, policy_rules=[], classification_rules=[], actor_username="op"
    )


def test_finding_opens_again_when_its_rule_is_removed(db_session: Session, seeded) -> None:
    """F-2772"""

    sid = int(seeded["stream_id"])
    finding = _finding(db_session, sid)
    _replace(db_session, sid, [_RULE])
    resolve_sensitive_finding(
        db_session, stream_id=sid, finding_id=finding.id, resolution="protection_applied", actor_username="op"
    )
    _replace(db_session, sid, [_RULE])
    assert finding.status == "resolved"

    _replace(db_session, sid, [])
    db_session.refresh(finding)
    assert (finding.status, finding.resolution, finding.resolved_at) == ("open", None, None)


def test_finding_opens_again_when_its_rule_is_switched_off(db_session: Session, seeded) -> None:
    """F-2772"""

    sid = int(seeded["stream_id"])
    finding = _finding(db_session, sid)
    _replace(db_session, sid, [_RULE])
    resolve_sensitive_finding(
        db_session, stream_id=sid, finding_id=finding.id, resolution="protection_applied", actor_username="op"
    )
    rule = db_session.query(StreamProtectionRule).filter(StreamProtectionRule.stream_id == sid).one()
    patch_protection_rule(db_session, stream_id=sid, rule_id=rule.id, enabled=False)
    assert finding.status == "open"


def test_false_positive_can_be_taken_back(db_session: Session, seeded) -> None:
    """F-2763"""

    from app.schema_drift_policy.orchestrator import _false_positive_paths

    sid = int(seeded["stream_id"])
    finding = _finding(db_session, sid, path="$.phone")
    resolve_sensitive_finding(
        db_session, stream_id=sid, finding_id=finding.id, resolution="false_positive", actor_username="op"
    )
    db_session.flush()
    assert _false_positive_paths(db_session, sid) == {"$.phone"}
    acknowledge_sensitive_finding(db_session, stream_id=sid, finding_id=finding.id, actor_username="op")
    db_session.flush()
    assert (finding.status, finding.resolution) == ("acknowledged", None)
    assert _false_positive_paths(db_session, sid) == set()


_HTTP_CONFIG = {
    "endpoint": "/events",
    "params": {"since": "{{checkpoint.last_timestamp}}"},
    "checkpoint": {"path": "$.seen.at"},
    "union_schema": {"fields": [{"field_path": "$.card", "field_type": "string", "sample_values": ["4111111111111111"]}]},
}
_EVENT = {"seen": {"at": "2026-12-27T01:00:00Z"}, "card": "4111111111111111", "email": "kim@example.com"}


def _since(checkpoint: dict, config: dict) -> Any:
    plan = build_shared_http_request(
        source_config={"base_url": "https://vendor.example"},
        stream_config=config,
        mode="runtime",
        checkpoint_value=checkpoint,
    )
    return plan.params["since"]


def test_export_has_no_event_data_and_an_import_resumes_at_the_same_position(
    client: TestClient, db_session: Session, seeded
) -> None:
    """F-2776"""

    sid = int(seeded["stream_id"])
    stream = db_session.get(Stream, sid)
    stream.config_json = _HTTP_CONFIG
    db_session.query(Checkpoint).filter(Checkpoint.stream_id == sid).delete()
    # An older checkpoint that has its position only inside the event.
    original = {"last_success_event": _EVENT}
    db_session.add(Checkpoint(stream_id=sid, checkpoint_type="CUSTOM_FIELD", checkpoint_value_json=original))
    db_session.commit()

    bundle = client.get("/api/v1/backup/workspace/export?include_checkpoints=true").json()
    raw = json.dumps(bundle)
    assert "4111111111111111" not in raw
    assert "kim@example.com" not in raw
    field = bundle["streams"][0]["config_json"]["union_schema"]["fields"][0]
    assert (field["field_path"], field["sample_values"]) == ("$.card", [])

    older = json.loads(raw)
    older["streams"][0]["config_json"] = _HTTP_CONFIG
    older["checkpoints"][0]["checkpoint_value_json"] = original
    for number, file in enumerate((bundle, older)):
        preview = client.post("/api/v1/backup/import/preview", json={"bundle": file, "mode": "additive"}).json()
        assert preview["ok"], preview
        applied = client.post(
            "/api/v1/backup/import/apply",
            json={
                "bundle": file,
                "mode": "additive",
                "confirm": True,
                "preview_token": preview["preview_token"],
                "on_name_conflict": "rename",
            },
        )
        assert applied.status_code == 200, applied.text
        new_id = applied.json()["created"]["stream_ids"][0]
        restored = db_session.query(Checkpoint).filter(Checkpoint.stream_id == new_id).one().checkpoint_value_json
        assert _since(restored, db_session.get(Stream, new_id).config_json) == "2026-12-27T01:00:00Z", number


def test_checkpoint_of_a_database_source_keeps_its_columns() -> None:
    """F-2776: the watermark column of the last row wins over the stored copy."""

    config = {"checkpoint_column": "updated", "checkpoint_order_column": "id"}
    stored = {
        "last_success_event": {"updated": "2026-01-02", "id": 7, "email": "kim@example.com"},
        "last_processed_db_watermark": "2026-01-01",
        "delivery_checkpoint": {"last_success_event": {"updated": "2026-01-02", "email": "kim@example.com"}},
    }
    exported = checkpoint_without_event(stored, config)
    assert "kim@example.com" not in json.dumps(exported)
    assert _extract_composite(exported, "updated", "id") == _extract_composite(stored, "updated", "id") == ("2026-01-02", 7)
    s3 = {"last_success_event": {"s3_key": "a/b", "s3_last_modified": "2026-01-01T00:00:00Z", "email": "x"}}
    assert checkpoint_without_event(s3, {})["last_success_event"] == {
        "s3_key": "a/b", "s3_last_modified": "2026-01-01T00:00:00Z",
    }


def test_import_never_creates_a_second_stream_with_the_same_name(client: TestClient, db_session: Session, seeded) -> None:
    """F-2777"""

    name = db_session.get(Stream, int(seeded["stream_id"])).name
    bundle = client.get("/api/v1/backup/workspace/export").json()
    connector_name = bundle["connectors"][0]["name"]
    preview = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
    assert {c["entity_type"] for c in preview["name_conflicts"]} == {"connector", "stream", "destination"}

    body = {"bundle": bundle, "mode": "additive", "confirm": True, "preview_token": preview["preview_token"]}
    applied = client.post("/api/v1/backup/import/apply", json={**body, "on_name_conflict": "rename"}).json()
    created = db_session.get(Stream, applied["created"]["stream_ids"][0])
    assert created.name == f"{name} (2)"
    assert {"stream", "connector"} <= {r["entity_type"] for r in applied["renamed"]}
    for item in applied["secrets_to_reenter"]:
        assert item["name"].endswith(" (2)")
        assert repr(item["name"]) in item["message"]

    # Only the Stream exists already: skip leaves it out and still creates its new Connector.
    bundle["connectors"][0]["name"] = f"{connector_name} elsewhere"
    preview = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
    body = {"bundle": bundle, "mode": "additive", "confirm": True, "preview_token": preview["preview_token"]}
    applied = client.post("/api/v1/backup/import/apply", json={**body, "on_name_conflict": "skip"}).json()
    assert applied["created"]["stream_ids"] == []
    assert "stream" in {s["entity_type"] for s in applied["skipped"]}
    assert db_session.query(Connector).filter(Connector.name == f"{connector_name} elsewhere").count() == 1


def test_clone_preview_says_that_checkpoints_are_not_copied(client: TestClient, db_session: Session, seeded) -> None:
    """F-2777"""

    sid = int(seeded["stream_id"])
    if db_session.query(Checkpoint).filter(Checkpoint.stream_id == sid).count() == 0:
        db_session.add(Checkpoint(stream_id=sid, checkpoint_type="CUSTOM_FIELD", checkpoint_value_json={"cursor": "1"}))
        db_session.commit()
    bundle = client.get("/api/v1/backup/workspace/export").json()
    preview = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "clone"}).json()
    assert preview["counts"]["checkpoints"] == 0
    assert "CLONE_WITHOUT_CHECKPOINTS" in {w["code"] for w in preview["warnings"]}
