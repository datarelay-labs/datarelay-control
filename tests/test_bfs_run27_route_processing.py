"""Regressions for the Route Processing defects of Browser Feature Scenario run 27."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.classification.engine import resolve_classification_level
from app.enrichments.models import Enrichment
from app.logs.models import DeliveryLog
from app.mappings.models import Mapping
from app.route_transform.models import RouteEnrichment
from app.schema_drift_policy.orchestrator import apply_schema_drift_policy_to_batch
from app.schema_observation.operator_workflow import acknowledge_field_drift
from app.sensitive_detection.models import SENSITIVITY_CLASS_PII, SENSITIVITY_CLASS_SECRET
from app.streams.models import Stream
from tests.test_bfs_run13_findings import _enable_drift, _held, _poll
from tests.test_schema_drift_policy_runtime import (
    _add_open_drift,
    _configure_nickname_mapping,
    _set_schema_drift_policy,
    _ssn_context,
)
from tests.test_stream_runner_e2e import _seed_stream_runtime
from tests.test_webhook_receiver_ingest import (  # noqa: F401
    _seed_webhook_stream,
    client,
    sent_webhook_batches,
)

EVENT = {"id": "evt-1", "user": {"nickname": "neo"}, "message": "m"}
BAD_JSONATA = {"mapping_mode": "full_event_jsonata", "jsonata_expression": '{ "user": actor.name, "bad": $nofunc( }'}
BAD_REGEX = {
    "mapping_mode": "full_event_regex",
    "regex_rules": [{"output_field": "user", "source_path": "$.message", "pattern": "user=([a-z]+"}],
}
BAD_CALCULATED = {"risk.score": {"type": "calculated", "target_field": "risk.score", "expression": "amount +* 2"}}
BAD_CONDITIONAL = {
    "sev": {
        "type": "conditional",
        "target_field": "sev",
        "conditions": [{"when": "severity ~~ (", "then": "high"}],
        "default": "low",
    }
}


# --- F-2734 / F-2735 ----------------------------------------------------------


@pytest.mark.parametrize("policy", ["require_review", "drop_field", "quarantine"])
def test_a_mapped_normal_field_is_a_known_field(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, policy: str
) -> None:
    _enable_drift(monkeypatch)
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    _configure_nickname_mapping(db_session, stream_id)
    mapping = db_session.query(Mapping).filter(Mapping.stream_id == stream_id).one()
    mapping.field_mappings_json = {**mapping.field_mappings_json, "nickname": "$.user.nickname"}
    _set_schema_drift_policy(db_session, stream_id, normal=policy, sensitive="auto_protect")
    _add_open_drift(db_session, stream_id, "$.user.nickname")

    sender = _poll(db_session, stream_id, [EVENT])
    assert [event["nickname"] for call in sender.calls for event in call["events"]] == ["neo"]
    assert _held(db_session, stream_id) == []


def test_acknowledge_ends_a_required_review(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_drift(monkeypatch)
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    _configure_nickname_mapping(db_session, stream_id)
    _set_schema_drift_policy(db_session, stream_id, normal="require_review", sensitive="auto_protect")
    finding = _add_open_drift(db_session, stream_id, "$.user.nickname")
    assert _poll(db_session, stream_id, [EVENT]).calls == []

    acknowledge_field_drift(db_session, stream_id=stream_id, finding_id=int(finding.id), actor_username="op")
    db_session.commit()
    assert len(_poll(db_session, stream_id, [{**EVENT, "id": "evt-2"}]).calls) == 1


def test_mapping_or_acknowledge_does_not_release_a_sensitive_field(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.settings.GDC_SCHEMA_DRIFT_POLICY_ENABLED", True)
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    finding = _add_open_drift(db_session, stream_id, "$.ssn")
    acknowledge_field_drift(db_session, stream_id=stream_id, finding_id=int(finding.id), actor_username="op")
    db_session.commit()
    result = apply_schema_drift_policy_to_batch(
        db_session,
        stream_id=stream_id,
        stream_config_json={"governance": {"schema_drift_policy": {"unknown_sensitive_field_policy": "auto_protect"}}},
        field_mappings={"event_id": "$.id", "ssn": "$.ssn"},
        enrichment_json={},
        enriched_events=[{"event_id": "1", "ssn": "000-00-0001"}],
        detection_context=_ssn_context(stream_id),
    )
    assert [rule.field_path for rule in result.ephemeral_protection_rules] == ["$.ssn"]


# --- F-2727 / F-2733 ----------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "body", "text"),
    [
        ("mapping-ui", {"mapping": {"field_mappings": BAD_JSONATA}}, "JSONata"),
        ("mapping-ui", {"mapping": {"field_mappings": BAD_REGEX}}, "regex"),
        (
            "mapping-ui",
            {
                "mapping": {
                    "field_mappings": {"transform_rules": [{"mode": "jsonata", "output_field": "x", "expression": "a +"}]}
                }
            },
            'rule "x"',
        ),
        ("mapping-ui", {"enrichment": {"enrichment": BAD_CALCULATED}}, 'rule "risk.score"'),
        ("mapping-ui", {"enrichment": {"enrichment": BAD_CONDITIONAL}}, 'rule "sev"'),
        ("mapping", {"field_mappings": BAD_JSONATA}, "JSONata"),
        ("enrichment", {"enrichment": BAD_CALCULATED}, 'rule "risk.score"'),
        ("route-mapping", {"inherit": False, "mapping": {"field_mappings": BAD_REGEX}}, "regex"),
        ("route-enrichment", {"inherit": False, "enrichment": {"enrichment": BAD_CONDITIONAL}}, 'rule "sev"'),
    ],
)
def test_a_rule_that_cannot_run_is_not_saved(
    client: TestClient,  # noqa: F811
    db_session: Session,
    path: str,
    body: dict[str, Any],
    text: str,
) -> None:
    seeded = _seed_webhook_stream(db_session, receiver_key="rx-bad-save")
    stream_id, route_id = seeded["stream_id"], seeded["route_ids"][0]
    url = {
        "mapping-ui": f"/api/v1/runtime/streams/{stream_id}/mapping-ui/save",
        "mapping": f"/api/v1/runtime/mappings/stream/{stream_id}/save",
        "enrichment": f"/api/v1/runtime/enrichments/stream/{stream_id}/save",
        "route-mapping": f"/api/v1/runtime/routes/{route_id}/mapping-ui/save",
        "route-enrichment": f"/api/v1/runtime/routes/{route_id}/enrichment-ui/save",
    }[path]
    before = dict(db_session.query(Mapping).filter(Mapping.stream_id == stream_id).one().field_mappings_json)
    response = client.post(url, json=body)
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["error_code"] == "TRANSFORM_CONFIG_INVALID"
    assert text in detail["message"]
    db_session.expire_all()
    assert db_session.query(Mapping).filter(Mapping.stream_id == stream_id).one().field_mappings_json == before


def _save_directly(db: Session, seeded: dict[str, Any], where: str) -> None:
    """A config that an import or an older version stored without the check."""

    stream_id = seeded["stream_id"]
    if where == "mapping":
        db.query(Mapping).filter(Mapping.stream_id == stream_id).one().field_mappings_json = dict(BAD_JSONATA)
    elif where == "enrichment":
        row = db.query(Enrichment).filter(Enrichment.stream_id == stream_id).first()
        if row is None:
            row = Enrichment(stream_id=stream_id, override_policy="KEEP_EXISTING", enabled=True)
            db.add(row)
        row.enrichment_json = dict(BAD_CALCULATED)
    else:
        db.add(
            RouteEnrichment(
                route_id=seeded["route_ids"][0],
                enrichment_json=dict(BAD_CONDITIONAL),
                override_policy="KEEP_EXISTING",
                enabled=True,
            )
        )
    db.commit()


@pytest.mark.parametrize("prefix", ["/api/v1/runtime/streams", "/api/v1/streams"])
@pytest.mark.parametrize("where", ["mapping", "enrichment", "route"])
def test_a_stream_with_a_rule_that_cannot_run_does_not_start(
    client: TestClient,  # noqa: F811
    db_session: Session,
    prefix: str,
    where: str,
) -> None:
    seeded = _seed_webhook_stream(db_session, receiver_key="rx-bad-start")
    stream = db_session.get(Stream, seeded["stream_id"])
    stream.enabled, stream.status = False, "STOPPED"
    _save_directly(db_session, seeded, where)

    response = client.post(f"{prefix}/{seeded['stream_id']}/start")
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error_code"] == "TRANSFORM_CONFIG_INVALID"
    db_session.expire_all()
    stream = db_session.get(Stream, seeded["stream_id"])
    assert (stream.enabled, stream.status) == (False, "STOPPED")


def test_the_producer_is_told_that_the_transform_failed(
    client: TestClient,  # noqa: F811
    db_session: Session,
    sent_webhook_batches: list[dict[str, Any]],  # noqa: F811
) -> None:
    seeded = _seed_webhook_stream(db_session, receiver_key="rx-bad-run")
    _save_directly(db_session, seeded, "mapping")
    response = client.post(
        "/api/v1/ingest/webhook/rx-bad-run",
        json={"id": "w1", "message": "m"},
        headers={"X-GDC-Webhook-Secret": "secret-1"},
    )
    assert response.status_code == 500
    assert response.json()["detail"]["error_code"] == "WEBHOOK_TRANSFORM_FAILED"
    assert sent_webhook_batches == []
    db_session.expire_all()
    failed = db_session.query(DeliveryLog).filter_by(stream_id=seeded["stream_id"], stage="run_failed").one()
    assert failed.error_code == "TRANSFORM_FAILED"


# --- F-2738 -------------------------------------------------------------------


def test_a_rule_for_one_class_does_not_lower_the_level_of_another() -> None:
    class Rule:
        enabled = True
        condition_json = {"sensitivity_class": SENSITIVITY_CLASS_PII}
        classification_level = "CONFIDENTIAL"

    level, matched = resolve_classification_level(
        finding_classes={SENSITIVITY_CLASS_PII, SENSITIVITY_CLASS_SECRET}, rules=[Rule()]
    )
    assert (level, matched) == ("RESTRICTED", 1)
