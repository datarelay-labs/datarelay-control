"""Regressions for the defects of Browser Feature Scenario run 14 (F-1402 .. F-1422)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.admin.support_bundle import _without_event_content
from app.backup.stream_rules import add_stream_rules, stream_rule_issues, stream_rule_rows
from app.connectors.auth.runtime_extra_strategies import _token_failure_text
from app.platform_admin.native_nginx_dispatch import NativeApplyOutcome
from app.platform_admin.repository import get_https_config_row
from app.protection.models import WIZARD_RULE_KIND_PROTECTION, StreamProtectionRule
from app.protection.operator_workflow import load_enabled_rules
from app.protection.wizard_rules import wizard_owned_rule_ids
from app.quarantine.recording import _customer_event
from app.runtime.run_outcome import run_outcome
from app.scheduler import process_state
from app.sensitive_detection.models import RESOLUTION_FALSE_POSITIVE, StreamSensitiveFinding
from tests.test_admin_settings_api import client as admin_client, tls_paths  # noqa: F401
from tests.test_bfs_run13_findings import _enable_drift, _held, _poll
from tests.test_schema_drift_policy_runtime import (
    _add_open_drift,
    _configure_nickname_mapping,
    _set_schema_drift_policy,
)
from tests.test_stream_runner_e2e import _seed_stream_runtime
from tests.test_wizard_data_protection_rules import _body, _stopped_stream, _url, client  # noqa: F401

EVENT = {"id": "evt-1", "user": {"nickname": "neo"}, "ssn": "123-45-6789", "message": "m"}


def _finding(db: Session, stream_id: int, **changes: Any) -> StreamSensitiveFinding:
    values: dict[str, Any] = {
        "stream_id": stream_id, "field_path": "$.ssn", "sensitivity_class": "pii", "detection_method": "field_name",
        "status": "resolved",
    }
    row = StreamSensitiveFinding(**{**values, **changes})
    db.add(row)
    db.flush()
    return row


def _protection_rule(db: Session, stream_id: int, **changes: Any) -> StreamProtectionRule:
    values: dict[str, Any] = {
        "stream_id": stream_id, "field_path": "$.ssn", "sensitivity_class": "pii", "protection_mode": "full_mask",
        "enabled": True, "created_by": "op",
    }
    row = StreamProtectionRule(**{**values, **changes})
    db.add(row)
    db.flush()
    return row


# --- F-1402 -----------------------------------------------------------------


@pytest.mark.parametrize("policy", ["require_review", "quarantine"])
@pytest.mark.parametrize("decision", ["none", "protect", "false_positive"])
def test_the_operators_decision_on_a_field_ends_the_hold(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, policy: str, decision: str
) -> None:
    _enable_drift(monkeypatch)
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    _configure_nickname_mapping(db_session, stream_id)
    _set_schema_drift_policy(db_session, stream_id, normal="pass_through", sensitive=policy)
    _add_open_drift(db_session, stream_id, "$.ssn")
    if decision == "protect":
        _protection_rule(db_session, stream_id)
    elif decision == "false_positive":
        _finding(db_session, stream_id, resolution=RESOLUTION_FALSE_POSITIVE)
    db_session.commit()

    sender = _poll(db_session, stream_id, [EVENT])
    if decision == "none":
        assert sender.calls == []
        assert len(_held(db_session, stream_id)) == 1
    else:
        assert len(sender.calls) == 1
        assert _held(db_session, stream_id) == []


def test_a_false_positive_field_still_follows_the_policy_for_normal_fields(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_drift(monkeypatch)
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    _configure_nickname_mapping(db_session, stream_id)
    _set_schema_drift_policy(db_session, stream_id, normal="quarantine", sensitive="auto_protect")
    _add_open_drift(db_session, stream_id, "$.ssn")
    _finding(db_session, stream_id, resolution=RESOLUTION_FALSE_POSITIVE)
    db_session.commit()

    assert _poll(db_session, stream_id, [EVENT]).calls == []
    assert len(_held(db_session, stream_id)) == 1


# --- F-1404 / F-1421 --------------------------------------------------------


def test_edit_stream_may_change_a_rule_made_from_a_finding(db_session: Session, client: TestClient) -> None:  # noqa: F811
    stream_id = _stopped_stream(db_session)
    finding = _finding(db_session, stream_id)
    _protection_rule(db_session, stream_id, source_finding_id=int(finding.id))
    db_session.commit()

    response = client.put(_url(stream_id), json=_body("hash", "audit_only"))
    assert response.status_code == 200, response.text
    db_session.expire_all()
    assert [rule.field_path for rule in load_enabled_rules(db_session, stream_id)] == ["$.message"]


def test_a_copied_stream_keeps_its_editable_rules(db_session: Session, client: TestClient) -> None:  # noqa: F811
    source_id = _stopped_stream(db_session)
    assert client.put(_url(source_id), json=_body("hash", "audit_only")).status_code == 200
    _protection_rule(db_session, source_id, field_path="$.api_made")
    db_session.commit()

    exported = stream_rule_rows(db_session, [source_id], mask=True)[source_id]
    assert stream_rule_issues(exported) == []
    copy_id = _stopped_stream(db_session)
    add_stream_rules(db_session, copy_id, exported)
    db_session.commit()

    owned = wizard_owned_rule_ids(db_session, copy_id)[WIZARD_RULE_KIND_PROTECTION]
    rules = db_session.query(StreamProtectionRule).filter_by(stream_id=copy_id).all()
    assert {rule.field_path: int(rule.id) in owned for rule in rules} == {"$.message": True, "$.api_made": False}


def test_an_import_with_a_malformed_ownership_flag_is_refused() -> None:
    rule = {"field_path": "$.a", "sensitivity_class": "pii", "protection_mode": "hash", "enabled": True}
    issues = stream_rule_issues({"protection_rules": [{**rule, "wizard_owned": "yes"}]})
    assert any("wizard_owned" in issue for issue in issues)


# --- F-1408 -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "events", "status", "failed", "held"),
    [
        ({"success_events": 0, "policy_withheld_route_count": 1, "route_delivery_failure_count": 0}, 2, "HELD", 0, 2),
        ({"success_events": 0, "policy_withheld_route_count": 1, "route_delivery_failure_count": 1}, 2, "FAILED", 2, 0),
        ({"success_events": 0}, 2, "FAILED", 2, 0),
        ({"success_events": 1, "policy_withheld_route_count": 1}, 2, "PARTIAL", 0, 1),
        ({"success_events": 2, "run_duration_ms": 41}, 2, "SUCCESS", 0, 0),
        ({}, 0, "NO_EVENTS", 0, 0),
    ],
)
def test_a_policy_hold_is_not_reported_as_a_failed_run(
    payload: dict[str, Any], events: int, status: str, failed: int, held: int
) -> None:
    outcome = run_outcome(payload, input_events=events)
    assert (outcome.status, outcome.failed, outcome.held) == (status, failed, held)
    assert outcome.duration_ms == payload.get("run_duration_ms", 0)


# --- F-1415 -----------------------------------------------------------------


def test_support_bundle_configuration_carries_no_event_content() -> None:
    masked = _without_event_content(
        {
            "receiver_key": "rx-0123456789",
            "last_success_event": {"email": "a@example.com"},
            "nested": [{"field": "$.email", "sample_values": ["a@example.com"], "payload_preview": "{...}"}],
            "sample_event": None,
            "polling_interval": 60,
        }
    )
    assert "example.com" not in str(masked) and "rx-0123456789" not in str(masked)
    assert masked["nested"][0]["field"] == "$.email"
    assert masked["sample_event"] is None
    assert masked["polling_interval"] == 60


# --- F-1416 / F-1417 --------------------------------------------------------


def _https_payload(enabled: bool) -> dict[str, Any]:
    return {
        "enabled": enabled,
        "certificate_ip_addresses": ["127.0.0.1"],
        "certificate_dns_names": [],
        "redirect_http_to_https": True,
        "certificate_valid_days": 90,
        "regenerate_certificate": enabled,
    }


def test_switching_https_off_on_a_new_install_works_the_first_time(
    admin_client: TestClient, db_session: Session, tls_paths: tuple[str, str], monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    live = {"http_port": 80, "https_port": 443, "tls_enabled": True, "redirect_http_to_https": True, "tls_active": True}
    monkeypatch.setattr("app.platform_admin.native_nginx_dispatch.active_listener_state", lambda: live)
    asked: list[bool] = []

    def apply(**kwargs: Any) -> NativeApplyOutcome:
        # The root helper reads the stored request: nothing may have switched it back on.
        asked.append(kwargs["tls_enabled"])
        assert get_https_config_row(db_session).enabled is kwargs["tls_enabled"]
        return NativeApplyOutcome("applied", "req-1", kwargs["tls_enabled"], "applied", "")

    monkeypatch.setattr("app.platform_admin.router.request_native_nginx_apply", apply)
    headers = {"host": "relay.example:28443", "x-forwarded-proto": "https"}
    response = admin_client.put("/api/v1/admin/https-settings", json=_https_payload(False), headers=headers)
    assert response.status_code == 200, response.text
    assert asked == [False]
    assert response.json()["reconnect_url"].startswith("http://relay.example")
    db_session.expire_all()
    assert get_https_config_row(db_session).enabled is False


def test_no_new_address_is_named_while_the_current_one_still_answers(
    admin_client: TestClient, db_session: Session, tls_paths: tuple[str, str], monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(
        "app.platform_admin.router.request_native_nginx_apply",
        lambda **_kwargs: NativeApplyOutcome("applied", "req-1", True, "applied", ""),
    )
    url = "/api/v1/admin/https-settings"
    over_https = admin_client.put(url, json=_https_payload(True), headers={"x-forwarded-proto": "https"})
    assert over_https.json()["reconnect_url"] is None
    over_http = admin_client.put(url, json=_https_payload(True), headers={"x-forwarded-proto": "http"})
    assert over_http.json()["reconnect_url"].startswith("https://")


# --- F-1418 -----------------------------------------------------------------


class _Thread:
    def __init__(self, running: bool = True) -> None:
        self.started_at = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)
        self._running = running

    def is_running(self) -> bool:
        return self._running

    def last_tick_at(self) -> datetime:
        return self.started_at

    def last_outcome_summary(self) -> str:
        return "ok"

    def delivery_logs_cleanup_metrics(self) -> dict[str, int]:
        return {"deleted": 3}

    def last_result(self) -> SimpleNamespace:
        return SimpleNamespace(
            status="OK", message="done", ensured_partitions=("p1",), orphan_partitions=(), failures=()
        )


def test_the_api_process_sees_the_scheduler_service(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.db.partition_maintenance_scheduler import get_partition_maintenance_scheduler
    from app.retention.scheduler import get_operational_retention_scheduler
    from app.scheduler import runtime_state

    monkeypatch.setattr(process_state, "lock_directory", lambda: tmp_path)
    monkeypatch.setattr("app.retention.scheduler._operational_retention_scheduler", None)
    monkeypatch.setattr("app.db.partition_maintenance_scheduler._partition_maintenance_scheduler", None)
    monkeypatch.setattr(runtime_state, "_scheduler_started_at", None)
    monkeypatch.setattr(runtime_state, "_scheduler_ref", None)
    assert get_operational_retention_scheduler() is None
    assert runtime_state.scheduler_started_at() is None

    started = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)

    def write(now: datetime | None = None) -> None:
        process_state.write_scheduler_process_state(
            started_at=started, active_workers=4, retention=_Thread(), partitions=_Thread(), now=now
        )

    write()
    retention, partitions = get_operational_retention_scheduler(), get_partition_maintenance_scheduler()
    assert retention is not None and retention.is_running()
    assert retention.delivery_logs_cleanup_metrics() == {"deleted": 3}
    assert partitions is not None and partitions.last_result().ensured_partitions == ["p1"]
    assert runtime_state.scheduler_started_at() == started
    assert runtime_state.active_worker_count() == 4

    # A scheduler that died without cleaning up is not reported as running.
    write(datetime.now(timezone.utc) - timedelta(minutes=5))
    assert get_operational_retention_scheduler() is None
    write()
    process_state.clear_scheduler_process_state()
    assert runtime_state.active_worker_count() is None


# --- smaller findings -------------------------------------------------------


def test_token_failure_names_the_answer_without_a_library_link() -> None:
    response = httpx.Response(401, request=httpx.Request("POST", "https://idp.example/token"))
    with pytest.raises(httpx.HTTPStatusError) as caught:
        response.raise_for_status()
    text = _token_failure_text(caught.value)
    assert "401" in text and "https://idp.example/token" in text
    assert "developer.mozilla.org" not in text


def test_deduplication_metadata_does_not_make_a_held_event_new() -> None:
    assert _customer_event({"id": "1", "__gdc_dedup_key": "abc"}) == _customer_event({"id": "1"})
    assert _customer_event({"id": "1"}) != _customer_event({"id": "2"})
