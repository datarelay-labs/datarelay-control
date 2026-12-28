"""Regression tests for the first Full User E2E pass (F-FUE1-*)."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from app.connectors.router import _build_remote_file_config_json
from app.connectors.schemas import ConnectorUpdate
from app.delivery.webhook_sender import _http_status_text
from app.governance_quarantine.service import _event_preview
from app.governance_violations.service import _resolve_policy_context
from app.http.shared_request_builder import build_shared_http_request
from app.runtime.operational_snapshot_service import _POLICY_DISPOSITION_PROBLEMS
from app.runtime.preview_service import _overlay_connector_auth_test_non_http_draft

_STREAM = {
    "endpoint": "/v1/orders",
    "params": {"since": "{{checkpoint.last_timestamp}}", "limit": "500"},
}


# ---------------------------------------------------------------- F-FUE1-01


@pytest.mark.parametrize("name", ["since", "cursor", "page", "next_token"])
def test_checkpoint_parameter_is_sent_whatever_its_name(name: str) -> None:
    stream = {"endpoint": "/v1/orders", "params": {name: "{{checkpoint.last_timestamp}}", "limit": "500"}}
    plan = build_shared_http_request(
        source_config={"base_url": "http://source"},
        stream_config=stream,
        mode="runtime",
        checkpoint_value={"last_timestamp": "2026-12-27T00:00:00Z"},
    )
    assert plan.params == {name: "2026-12-27T00:00:00Z", "limit": "500"}


def test_checkpoint_parameter_named_since_is_sent_by_the_test() -> None:
    plan = build_shared_http_request(
        source_config={"base_url": "http://source"},
        stream_config=_STREAM,
        mode="api_test",
        api_test_checkpoint={"last_timestamp": "2026-12-27T00:00:00Z"},
    )
    assert plan.params["since"] == "2026-12-27T00:00:00Z"


@pytest.mark.parametrize("checkpoint", [None, {}])
@pytest.mark.parametrize("name", ["last_timestamp", "last_timestamp_ms", "cursor", "next_cursor"])
def test_first_request_sends_the_start_value_of_the_test(checkpoint: dict | None, name: str) -> None:
    """The source test sends since=0; leaving it out made the first run start elsewhere (BFS F-2908)."""
    stream = {"endpoint": "/v1/orders", "params": {"since": "{{checkpoint.%s}}" % name, "limit": "500"}}
    source = {"base_url": "http://source"}
    # The start position that the source test uses when nothing is saved (preview_service).
    neutral = {"cursor": "0", "value": "0", "last_seen": "0", "last_timestamp": "0", "last_timestamp_ms": "0", "next_cursor": "0"}
    tested = build_shared_http_request(
        source_config=source, stream_config=stream, mode="api_test", api_test_checkpoint=neutral
    )
    first_run = build_shared_http_request(
        source_config=source, stream_config=stream, mode="runtime", checkpoint_value=checkpoint
    )
    assert first_run.params == {"since": "0", "limit": "500"}
    assert first_run.params == tested.params


@pytest.mark.parametrize("checkpoint", [None, {}])
def test_first_request_has_no_empty_since(checkpoint: dict | None) -> None:
    plan = build_shared_http_request(
        source_config={"base_url": "http://source"},
        stream_config={"endpoint": "/v1/orders", "params": {"since": "{{checkpoint.last_event_id}}", "limit": "500"}},
        mode="runtime",
        checkpoint_value=checkpoint,
    )
    assert plan.params == {"limit": "500"}


# ---------------------------------------------------------------- F-FUE1-08 / F-FUE1-09


def _policy(name: str, status: str) -> SimpleNamespace:
    return SimpleNamespace(id=1, name=name, status=status, version=1, policy_json={})


@pytest.mark.parametrize("status", ["DRAFT", "ACTIVE"])
def test_held_event_keeps_the_rule_that_held_it(status: str) -> None:
    ctx = _resolve_policy_context(
        None,  # type: ignore[arg-type]
        stream_id=5,
        stream_policies={5: [_policy("restricted-hold", status)]},  # type: ignore[dict-item]
        runtime_policy_names=["Wizard: personal data delivery ($.user.email)"],
    )
    assert ctx.policy_name == "Wizard: personal data delivery ($.user.email)"
    assert ctx.policy_id is None


def test_policy_with_the_recorded_name_is_still_linked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.governance_violations.service.build_policy_preview", lambda _json: {})
    ctx = _resolve_policy_context(
        None,  # type: ignore[arg-type]
        stream_id=5,
        stream_policies={5: [_policy("Hold PII", "ACTIVE")]},  # type: ignore[dict-item]
        runtime_policy_names=["hold pii"],
    )
    assert (ctx.policy_id, ctx.policy_name) == (1, "Hold PII")


def test_event_preview_leaves_sensitive_values_out() -> None:
    preview = _event_preview(
        [
            {
                "alert_id": "al-4",
                "rule": "x" * 200,
                "email": "kim@example.com",
                "password": "hunter2",
                "user": {"name": "kim"},
                "severity": "high",
                "classification_level": "RESTRICTED",
            }
        ],
        sensitive_paths={"$.email"},
    )
    assert preview == {"alert_id": "al-4", "rule": "x" * 80, "severity": "high"}


# ---------------------------------------------------------------- F-FUE1-07 / F-FUE1-10


def test_webhook_error_has_no_library_help_link() -> None:
    response = httpx.Response(503, request=httpx.Request("POST", "http://receiver/soc"))
    with pytest.raises(httpx.HTTPStatusError) as err:
        response.raise_for_status()
    assert "developer.mozilla.org" in str(err.value)
    text = _http_status_text(err.value)
    assert "503 Service Unavailable" in text
    assert "mozilla" not in text


def test_policy_outcomes_are_not_called_delivery_failures() -> None:
    assert set(_POLICY_DISPOSITION_PROBLEMS) == {"policy_quarantine", "policy_review_required", "policy_blocked"}
    assert not any("failing" in title for title, _ in _POLICY_DISPOSITION_PROBLEMS.values())


# ---------------------------------------------------------------- F-FUE1-13

_SAVED = {
    "connector_type": "remote_file",
    "host": "files.example",
    "port": 22,
    "username": "gdc",
    "private_key": "OLD KEY",
    "private_key_passphrase": "OLD PASS",
}


def _update(**fields: object) -> ConnectorUpdate:
    return ConnectorUpdate(expected_updated_at="2026-12-27T00:00:00Z", **fields)


def test_saved_private_key_can_be_replaced_by_a_password() -> None:
    config = _build_remote_file_config_json(
        _update(remote_password="new", remote_private_key="", remote_private_key_clear=True),
        existing=_SAVED,
        partial=True,
    )
    assert config["password"] == "new"
    assert "private_key" not in config
    assert "private_key_passphrase" not in config


def test_blank_private_key_alone_keeps_the_saved_one() -> None:
    config = _build_remote_file_config_json(
        _update(remote_password="new", remote_private_key=""), existing=_SAVED, partial=True
    )
    assert config["private_key"] == "OLD KEY"


def test_removing_the_only_sign_in_is_refused() -> None:
    with pytest.raises(HTTPException) as err:
        _build_remote_file_config_json(_update(remote_private_key_clear=True), existing=_SAVED, partial=True)
    assert "remote_password or remote_private_key" in str(err.value.detail)


def test_connection_test_does_not_use_a_removed_key() -> None:
    draft = {
        "source_type": "REMOTE_FILE_POLLING",
        "connector_type": "remote_file",
        "host": "files.example",
        "port": 22,
        "remote_username": "gdc",
        "remote_password": "typed",
        "remote_private_key": "",
        "remote_private_key_clear": True,
    }
    out = _overlay_connector_auth_test_non_http_draft("REMOTE_FILE_POLLING", dict(_SAVED), draft)
    assert out["password"] == "typed"
    assert not out.get("private_key")
    assert not out.get("private_key_passphrase")
    assert "remote_private_key_clear" not in out
