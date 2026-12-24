"""BFS F-1001: schema drift policy on Routes that override the shared Transform."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.mappings.models import Mapping
from app.quarantine.models import StreamQuarantineEvent
from app.route_transform.models import RouteMapping
from app.runners.stream_loader import load_stream_context
from app.streams.models import Stream
from tests.test_stream_runner_e2e import _FakePoller, _FakeWebhookSender, _build_runner, _seed_stream_runtime

_SSN = "123-45-6789"
_FULL_EVENT_REGEX = {
    "mapping_mode": "full_event_regex",
    "preserve_source_fields": False,
    "regex_rules": [
        {"output_field": "rx_word", "source_path": "$.message", "pattern": r"^(\w+)", "capture_group": 1},
    ],
}
_FULL_EVENT_JSONATA = {"mapping_mode": "full_event_jsonata", "jsonata_expression": '{"eid": id}'}
_ROUTE_FIELDS = {"event_id": "$.id", "message": "$.message"}


def _seed(
    db: Session,
    *,
    shared: dict[str, Any],
    route_mapping: dict[str, Any] | None,
    sensitive_policy: str | None = None,
    route_override: dict[str, Any] | None = None,
) -> tuple[int, int, int]:
    """Two Routes: the first inherits the shared Transform, the second may override it."""

    fixture = _seed_stream_runtime(db, failure_policies=["LOG_AND_CONTINUE", "LOG_AND_CONTINUE"])
    stream_id = fixture["stream_id"]
    inherited, overriding = fixture["route_ids"]
    db.query(Mapping).filter(Mapping.stream_id == stream_id).one().field_mappings_json = dict(shared)
    if route_mapping is not None:
        db.add(RouteMapping(route_id=overriding, field_mappings_json=dict(route_mapping)))
    governance: dict[str, Any] = {}
    if sensitive_policy is not None:
        governance["schema_drift_policy"] = {
            "unknown_normal_field_policy": "pass_through",
            "unknown_sensitive_field_policy": sensitive_policy,
        }
    if route_override is not None:
        governance["route_overrides"] = [{"route_id": overriding, "enabled": True, **route_override}]
    if governance:
        stream = db.query(Stream).filter_by(id=stream_id).one()
        stream.config_json = {**dict(stream.config_json or {}), "governance": governance}
    db.commit()
    return stream_id, inherited, overriding


def _run(db: Session, stream_id: int, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], dict[int, dict[str, Any]], list[dict[str, Any]]]:
    monkeypatch.setattr("app.config.settings.GDC_ROUTE_PROCESSING_ENABLED", True)
    monkeypatch.setattr("app.config.settings.GDC_PROTECTION_ENABLED", True)
    monkeypatch.setattr("app.config.settings.GDC_SENSITIVE_DETECTION_ENABLED", True)
    monkeypatch.setattr("app.config.settings.GDC_SCHEMA_DRIFT_POLICY_ENABLED", True)
    runner = _build_runner(
        poller=_FakePoller(response={"items": [{"id": "e1", "message": "hello", "vendor": "acme", "ssn": _SSN}]}),
        webhook_sender=_FakeWebhookSender(),
    )
    delivered: dict[int, dict[str, Any]] = {}
    logs: list[dict[str, Any]] = []
    deliver, log = runner._deliver_single_route, runner._log

    def _capture(stream: Any, route_ctx: Any, events: list[dict[str, Any]]) -> Any:
        delivered[int(route_ctx.route_id)] = dict(events[0])
        return deliver(stream, route_ctx, events)

    def _capture_log(payload: dict[str, Any]) -> None:
        logs.append(dict(payload))
        log(payload)

    runner._deliver_single_route = _capture  # type: ignore[method-assign]
    runner._log = _capture_log  # type: ignore[method-assign]
    summary = runner.run(load_stream_context(db, stream_id), db=db)
    return summary, delivered, logs


@pytest.mark.parametrize("shared", [_FULL_EVENT_REGEX, _FULL_EVENT_JSONATA], ids=["regex", "jsonata"])
@pytest.mark.parametrize(
    "route_mapping",
    [
        _ROUTE_FIELDS,
        {"transform_rules": [{"mode": "jsonata", "output_field": "tag", "expression": "id"}]},
    ],
    ids=["mapped-fields", "advanced-rules-only"],
)
def test_new_sensitive_field_is_masked_on_override_route_when_shared_transform_drops_it(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, shared: dict[str, Any], route_mapping: dict[str, Any]
) -> None:
    stream_id, inherited, overriding = _seed(db_session, shared=shared, route_mapping=route_mapping)
    summary, delivered, logs = _run(db_session, stream_id, monkeypatch)

    assert "ssn" not in delivered[inherited]
    assert delivered[overriding]["ssn"] == "***6789"
    assert _SSN not in str(delivered)
    assert summary["route_auto_protect_count"] == 1
    applied = [item for item in logs if item.get("stage") == "schema_drift_policy_auto_protect_applied"]
    assert [(item.get("route_id"), item["field_path"]) for item in applied] == [(overriding, "$.ssn")]


def test_renamed_route_output_path_is_masked(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """A confirmed drift field that the Route nests elsewhere is masked at the Route's own path."""

    from tests.test_schema_drift_policy_runtime import _add_open_drift

    stream_id, _inherited, overriding = _seed(
        db_session,
        shared=_FULL_EVENT_REGEX,
        route_mapping={"event_id": "$.id", "national_id": "$.ssn", "unmapped_fields_policy": "drop_unmapped"},
    )
    _add_open_drift(db_session, stream_id, "$.ssn")
    _summary, delivered, _logs = _run(db_session, stream_id, monkeypatch)
    assert delivered[overriding]["national_id"] == "***6789"
    assert _SSN not in str(delivered)


def test_audit_only_route_override_still_wins(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    stream_id, _inherited, overriding = _seed(
        db_session,
        shared=_FULL_EVENT_REGEX,
        route_mapping=_ROUTE_FIELDS,
        route_override={"field_path": "$.ssn", "protection_action": "audit_only"},
    )
    _summary, delivered, _logs = _run(db_session, stream_id, monkeypatch)
    assert delivered[overriding]["ssn"] == _SSN


def test_unknown_sensitive_quarantine_holds_only_the_route_that_carries_the_field(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_schema_drift_policy_runtime import _add_open_drift

    stream_id, inherited, overriding = _seed(
        db_session, shared=_FULL_EVENT_REGEX, route_mapping=_ROUTE_FIELDS, sensitive_policy="quarantine"
    )
    _add_open_drift(db_session, stream_id, "$.ssn")
    _summary, delivered, _logs = _run(db_session, stream_id, monkeypatch)
    assert set(delivered) == {inherited}
    held = db_session.query(StreamQuarantineEvent).filter_by(stream_id=stream_id).all()
    assert [int(row.route_id) for row in held] == [overriding]


def test_unknown_sensitive_drop_field_removes_it_on_the_override_route(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_schema_drift_policy_runtime import _add_open_drift

    stream_id, _inherited, overriding = _seed(
        db_session, shared=_FULL_EVENT_REGEX, route_mapping=_ROUTE_FIELDS, sensitive_policy="drop_field"
    )
    _add_open_drift(db_session, stream_id, "$.ssn")
    _summary, delivered, _logs = _run(db_session, stream_id, monkeypatch)
    assert "ssn" not in delivered[overriding]


def test_per_field_shared_transform_result_is_unchanged(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: both Routes already masked the field, and no rule is added twice."""

    stream_id, inherited, overriding = _seed(
        db_session, shared={"event_id": "$.id", "message": "$.message"}, route_mapping=_ROUTE_FIELDS
    )
    summary, delivered, _logs = _run(db_session, stream_id, monkeypatch)
    assert delivered[inherited]["ssn"] == delivered[overriding]["ssn"] == "***6789"
    assert summary["route_auto_protect_count"] == 2


def test_inheriting_routes_reuse_the_shared_result(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.schema_drift_policy.orchestrator as orchestrator

    calls: list[int] = []
    original = orchestrator.apply_schema_drift_policy_to_batch

    def _count(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(orchestrator, "apply_schema_drift_policy_to_batch", _count)
    stream_id, _inherited, _other = _seed(db_session, shared=_ROUTE_FIELDS, route_mapping=None)
    _run(db_session, stream_id, monkeypatch)
    assert len(calls) == 1
