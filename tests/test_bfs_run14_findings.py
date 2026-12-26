"""Regressions for defects found while preparing Browser Feature Scenario run 14."""

from __future__ import annotations

import json
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.destinations.adapters.registry import DestinationAdapterRegistry
from app.governance_quarantine.service import get_governance_quarantine_detail
from app.governance_violations.service import _humanize_quarantine_reason
from app.quarantine.service import discard_quarantine_event, execute_quarantine_release
from tests.test_bfs_run13_findings import _enable_drift, _held, _poll, _quarantine_all
from tests.test_schema_drift_policy_runtime import (
    _add_open_drift,
    _configure_nickname_mapping,
    _set_schema_drift_policy,
)
from tests.test_stream_runner_e2e import _FakeWebhookSender, _seed_stream_runtime

EVENT = {"id": "evt-1", "user": {"nickname": "neo"}, "ssn": "123-45-6789", "message": "m"}


@pytest.mark.parametrize(
    ("normal", "sensitive", "held", "nickname_kept", "held_paths"),
    [
        # Before the fix the stronger of the two policies was the only one applied: the first
        # case delivered the number that was waiting for review, the second the dropped field.
        ("drop_field", "require_review", True, False, ["$.ssn"]),
        ("drop_field", "auto_protect", False, False, []),
        ("require_review", "auto_protect", True, True, ["$.user.nickname"]),
        ("quarantine", "auto_protect", True, True, ["$.user.nickname"]),
        ("quarantine", "drop_field", True, True, ["$.user.nickname"]),
    ],
)
def test_each_new_field_follows_its_own_drift_policy(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    normal: str,
    sensitive: str,
    held: bool,
    nickname_kept: bool,
    held_paths: list[str],
) -> None:
    _enable_drift(monkeypatch)
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    _configure_nickname_mapping(db_session, stream_id)
    _set_schema_drift_policy(db_session, stream_id, normal=normal, sensitive=sensitive)
    _add_open_drift(db_session, stream_id, "$.user.nickname")
    db_session.commit()

    sender = _poll(db_session, stream_id, [EVENT])
    rows = _held(db_session, stream_id)
    if held:
        assert sender.calls == []
        (row,) = rows
        events: list[dict[str, Any]] = row.protected_payload_json["events"]
        fields = [item["field_path"] for item in row.metadata_json["held_fields"]]
        assert len(fields) == len(held_paths)
        assert [("ssn" in path) for path in fields] == [("ssn" in path) for path in held_paths]
        detail = get_governance_quarantine_detail(db_session, int(row.id))
        assert detail is not None
        assert [item.field_path for item in detail.quarantine_metadata.held_fields] == fields
    else:
        assert rows == []
        events = [event for call in sender.calls for event in call["events"]]
        assert len(events) == 1
    text = json.dumps(events)
    assert ("neo" in text) is nickname_kept
    # Only a field that is itself waiting for the decision keeps its value.
    assert ("123-45-6789" in text) is (sensitive == "require_review")


@pytest.mark.parametrize(
    ("reason", "label"),
    [
        ("policy:require_review:schema_drift_require_review", "Schema drift policy \u2014 Needs review"),
        ("policy:require_review:delivery_behavior_require_review", "Delivery policy \u2014 Needs review"),
    ],
)
def test_review_reason_is_written_for_an_operator(reason: str, label: str) -> None:
    assert _humanize_quarantine_reason(reason) == label


def test_an_event_is_held_by_one_open_record_only(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    # F-1325: the second poll held the first event again, so releasing the second record
    # delivered an event that the operator had discarded in the first one.
    _enable_drift(monkeypatch)
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    _quarantine_all(db_session, stream_id)
    first = {"id": "evt-1", "user": {"nickname": "a"}, "message": "m"}
    second = {"id": "evt-2", "user": {"nickname": "b"}, "message": "m"}
    _poll(db_session, stream_id, [first])
    _poll(db_session, stream_id, [first, second])
    _poll(db_session, stream_id, [first, second])
    held = [[event["event_id"] for event in row.protected_payload_json["events"]] for row in _held(db_session, stream_id)]
    assert held == [["evt-1"], ["evt-2"]]

    rows = _held(db_session, stream_id)
    discard_quarantine_event(db_session, int(rows[0].id))
    db_session.commit()
    sender = _FakeWebhookSender()
    released = execute_quarantine_release(
        db_session, int(rows[1].id), destination_registry=DestinationAdapterRegistry(webhook_sender=sender)
    )
    assert released["outcome"] == "released"
    assert [event["event_id"] for call in sender.calls for event in call["events"]] == ["evt-2"]
