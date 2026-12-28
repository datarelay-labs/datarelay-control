"""Atomic replace of Stream Wizard data-protection rules (BFS F-003)."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.classification.models import StreamClassificationRule
from app.database import get_db
from app.protection.models import StreamPolicyRule, StreamProtectionRule, StreamWizardRuleOwner
from app.protection.policy_operator_workflow import create_policy_rule
from app.runtime.router import router as runtime_router
from app.streams.models import Stream
from tests.test_stream_runner_e2e import _seed_stream_runtime


@pytest.fixture
def client(db_session: Session) -> TestClient:
    app = FastAPI()
    app.include_router(runtime_router, prefix="/api/v1/runtime")
    app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(app)


def _stopped_stream(db: Session) -> int:
    stream_id = int(_seed_stream_runtime(db)["stream_id"])
    row = db.query(Stream).filter(Stream.id == stream_id).one()
    row.status = "STOPPED"
    db.commit()
    return stream_id


def _body(mode: str, action: str) -> dict:
    return {
        "protection_rules": [
            {"field_path": "$.message", "sensitivity_class": "pii", "protection_mode": mode, "enabled": True}
        ],
        "policy_rules": [
            {"name": "Wizard pii", "enabled": True, "condition_json": {"sensitivity_class": "pii"}, "action_type": action}
        ],
        "classification_rules": [],
    }


def _url(stream_id: int) -> str:
    return f"/api/v1/runtime/streams/{stream_id}/data-protection/wizard-rules"


def test_wizard_rules_are_created_owned_and_replaced(db_session: Session, client: TestClient) -> None:
    stream_id = _stopped_stream(db_session)

    first = client.put(_url(stream_id), json=_body("hash", "audit_only"))
    assert first.status_code == 200, first.text
    assert first.json()["created"] == {"protection": 1, "policy": 1, "classification": 0}
    assert db_session.query(StreamWizardRuleOwner).filter_by(stream_id=stream_id).count() == 2

    second = client.put(_url(stream_id), json=_body("full_mask", "quarantine"))
    assert second.status_code == 200, second.text
    assert second.json()["removed"]["protection"] == 1
    db_session.expire_all()
    protection = db_session.query(StreamProtectionRule).filter_by(stream_id=stream_id).all()
    policy = db_session.query(StreamPolicyRule).filter_by(stream_id=stream_id).all()
    assert [r.protection_mode for r in protection] == ["full_mask"]
    assert [r.action_type for r in policy] == ["quarantine"]

    cleared = client.put(
        _url(stream_id), json={"protection_rules": [], "policy_rules": [], "classification_rules": []}
    )
    assert cleared.status_code == 200, cleared.text
    db_session.expire_all()
    assert db_session.query(StreamProtectionRule).filter_by(stream_id=stream_id).count() == 0
    assert db_session.query(StreamPolicyRule).filter_by(stream_id=stream_id).count() == 0
    assert db_session.query(StreamClassificationRule).filter_by(stream_id=stream_id).count() == 0
    assert db_session.query(StreamWizardRuleOwner).filter_by(stream_id=stream_id).count() == 0


def test_rules_not_written_by_the_wizard_are_never_replaced(db_session: Session, client: TestClient) -> None:
    stream_id = _stopped_stream(db_session)
    assert client.put(_url(stream_id), json=_body("hash", "audit_only")).status_code == 200
    create_policy_rule(
        db_session, stream_id=stream_id, name="Operator rule", enabled=True,
        condition_json={"sensitivity_class": "secret"}, action_type="audit_only",
    )
    db_session.commit()

    refused = client.put(_url(stream_id), json=_body("full_mask", "quarantine"))
    assert refused.status_code == 409
    assert refused.json()["detail"]["error_code"] == "WIZARD_RULES_NOT_OWNED"
    db_session.expire_all()
    assert [r.protection_mode for r in db_session.query(StreamProtectionRule).filter_by(stream_id=stream_id)] == [
        "hash"
    ]
    assert db_session.query(StreamPolicyRule).filter_by(stream_id=stream_id).count() == 2


def test_running_stream_rules_are_replaced_in_one_step(db_session: Session, client: TestClient) -> None:
    stream_id = _stopped_stream(db_session)
    assert client.put(_url(stream_id), json=_body("hash", "audit_only")).status_code == 200
    row = db_session.query(Stream).filter(Stream.id == stream_id).one()
    row.status = "RUNNING"
    db_session.commit()

    replaced = client.put(_url(stream_id), json=_body("full_mask", "quarantine"))
    assert replaced.status_code == 200, replaced.text
    db_session.expire_all()
    assert [r.protection_mode for r in db_session.query(StreamProtectionRule).filter_by(stream_id=stream_id)] == [
        "full_mask"
    ]
    assert db_session.query(StreamWizardRuleOwner).filter_by(stream_id=stream_id).count() == 2


def test_invalid_rule_rolls_back_the_whole_replace(db_session: Session, client: TestClient) -> None:
    stream_id = _stopped_stream(db_session)
    assert client.put(_url(stream_id), json=_body("hash", "audit_only")).status_code == 200
    bad = _body("full_mask", "quarantine")
    bad["classification_rules"] = [
        {"name": " ", "enabled": True, "condition_json": {"sensitivity_class": "pii"}, "classification_level": "INTERNAL"}
    ]
    resp = client.put(_url(stream_id), json=bad)
    assert resp.status_code in (400, 422)
    db_session.expire_all()
    assert [r.protection_mode for r in db_session.query(StreamProtectionRule).filter_by(stream_id=stream_id)] == [
        "hash"
    ]
    assert [r.action_type for r in db_session.query(StreamPolicyRule).filter_by(stream_id=stream_id)] == [
        "audit_only"
    ]
