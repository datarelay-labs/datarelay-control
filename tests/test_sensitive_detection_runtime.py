"""M5 sensitive detection — service hook (non-blocking)."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.sensitive_detection import service as sensitive_detection_service
from app.sensitive_detection.models import StreamSensitiveFinding


@pytest.fixture
def sensitive_runtime_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.config.settings.GDC_SENSITIVE_DETECTION_ENABLED", True)
    monkeypatch.setattr("app.config.settings.GDC_SENSITIVE_DETECTION_CONFIRM_RUNS", 1)


def _seed_stream(db_session: Session) -> int:
    from app.connectors.models import Connector
    from app.sources.models import Source
    from app.streams.models import Stream

    connector = Connector(name="sens-run-conn", description="", status="STOPPED")
    db_session.add(connector)
    db_session.flush()
    source = Source(
        connector_id=connector.id,
        source_type="HTTP_API_POLLING",
        config_json={},
        auth_json={},
        enabled=True,
    )
    db_session.add(source)
    db_session.flush()
    stream = Stream(
        connector_id=connector.id,
        source_id=source.id,
        name="sens-run-stream",
        stream_type="HTTP_API_POLLING",
        config_json={},
        enabled=True,
        status="STOPPED",
    )
    db_session.add(stream)
    db_session.commit()
    return stream.id


def test_detect_sensitive_fields_does_not_abort_on_failure(
    db_session: Session,
    sensitive_runtime_settings: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream_id = _seed_stream(db_session)

    def _boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("app.sensitive_detection.service.persist_sensitive_hits", _boom)

    sensitive_detection_service.detect_sensitive_fields(
        db_session,
        stream_id=stream_id,
        events=[{"api_key": "v"}],
    )


def test_detect_sensitive_fields_persists(
    db_session: Session,
    sensitive_runtime_settings: None,
) -> None:
    stream_id = _seed_stream(db_session)

    sensitive_detection_service.detect_sensitive_fields(
        db_session,
        stream_id=stream_id,
        events=[{"refresh_token": "t"}],
    )
    db_session.commit()

    rows = list(
        db_session.execute(
            select(StreamSensitiveFinding).where(StreamSensitiveFinding.stream_id == stream_id)
        ).scalars()
    )
    assert len(rows) >= 1
    assert any("refresh_token" in r.field_path for r in rows)


def test_stream_protection_rules_declare_finding_classes(
    db_session: Session,
    sensitive_runtime_settings: None,
) -> None:
    """BFS F-102: a field the operator protected as personal data counts as that class,
    even when the detector does not recognise its name, so classification and policy
    rules on that class match. The declared class is not stored as a detector finding."""
    from app.classification.engine import classify_batch
    from app.protection.models import StreamProtectionRule

    stream_id = _seed_stream(db_session)
    db_session.add(
        StreamProtectionRule(
            stream_id=stream_id,
            field_path="$.email_like",
            sensitivity_class="pii",
            protection_mode="full_mask",
            enabled=True,
            created_by="test",
        )
    )
    db_session.add(
        StreamProtectionRule(
            stream_id=stream_id,
            field_path="$.absent_field",
            sensitivity_class="secret",
            protection_mode="hash",
            enabled=True,
            created_by="test",
        )
    )
    db_session.commit()

    events = [{"id": 1, "email_like": "operator at example"}]
    ctx = sensitive_detection_service.detect_sensitive_fields(db_session, stream_id=stream_id, events=events)
    db_session.commit()

    assert ctx is not None
    assert "pii" in ctx.finding_classes
    assert "secret" not in ctx.finding_classes
    declared = [f for f in ctx.findings if f.get("detection_method") == "declared_protection_rule"]
    assert [f["field_path"] for f in declared] == ["$.email_like"]

    class _Rule:
        enabled = True
        condition_json = {"sensitivity_class": "pii"}
        classification_level = "CONFIDENTIAL"

    result = classify_batch(events, stream_id=stream_id, rules=[_Rule()], findings=ctx.findings)
    assert result.matched_rule_count == 1
    assert result.classification_level == "CONFIDENTIAL"

    stored = list(
        db_session.execute(
            select(StreamSensitiveFinding).where(StreamSensitiveFinding.stream_id == stream_id)
        ).scalars()
    )
    assert all(row.detection_method != "declared_protection_rule" for row in stored)


def test_audit_only_governance_rules_declare_finding_classes(
    db_session: Session,
    sensitive_runtime_settings: None,
) -> None:
    """BFS F-303: "Audit only" stores no field protection rule, but the field is still
    declared sensitive, so it keeps its classification instead of falling to INTERNAL."""
    from app.classification.engine import classify_batch
    from app.streams.models import Stream

    stream_id = _seed_stream(db_session)
    stream = db_session.get(Stream, stream_id)
    stream.config_json = {
        "governance": {
            "enabled": True,
            "rules": [
                {
                    "field_path": "$.email_like",
                    "sensitivity_type": "pii",
                    "default_protection_action": "audit",
                    "default_delivery_behavior": "continue",
                    "enabled": True,
                },
                {
                    "field_path": "$.token_like",
                    "sensitivity_type": "secret",
                    "default_protection_action": "audit",
                    "default_delivery_behavior": "continue",
                    "enabled": False,
                },
            ],
            "route_overrides": [],
        }
    }
    db_session.commit()

    events = [{"id": 1, "email_like": "operator at example", "token_like": "x"}]
    ctx = sensitive_detection_service.detect_sensitive_fields(db_session, stream_id=stream_id, events=events)
    db_session.commit()

    assert ctx is not None
    assert "pii" in ctx.finding_classes
    assert "secret" not in ctx.finding_classes
    result = classify_batch(events, stream_id=stream_id, rules=[], findings=ctx.findings)
    assert result.classification_level == "CONFIDENTIAL"
