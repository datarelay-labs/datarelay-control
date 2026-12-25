"""Regressions for the findings of Browser Feature Scenario run 13 (head 527fb8f9)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import paramiko
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.checkpoints.models import Checkpoint
from app.destinations.models import Destination
from app.logs.models import DeliveryLog
from app.quarantine.models import (
    QUARANTINE_SOURCE_POLICY,
    QUARANTINE_STATUS_DISCARDED,
    QUARANTINE_STATUS_QUARANTINED,
    StreamQuarantineEvent,
)
from app.quarantine.service import discard_quarantine_event, execute_quarantine_release
from app.routes.models import Route
from app.runners.stream_loader import load_stream_context
from app.schema_drift_policy.orchestrator import apply_schema_drift_policy_to_batch
from app.streams.models import Stream
from tests.test_schema_drift_policy_runtime import (
    _add_open_drift,
    _configure_nickname_mapping,
    _set_schema_drift_policy,
    _ssn_context,
)
from tests.test_stream_runner_e2e import _FakePoller, _FakeWebhookSender, _build_runner, _seed_stream_runtime
from tests.test_webhook_receiver_ingest import _seed_webhook_stream, client, sent_webhook_batches  # noqa: F401


def _checkpoint(db: Session, stream_id: int) -> Any:
    db.expire_all()
    return db.query(Checkpoint).filter_by(stream_id=stream_id).one().checkpoint_value_json


def _held(db: Session, stream_id: int) -> list[StreamQuarantineEvent]:
    db.expire_all()
    return db.query(StreamQuarantineEvent).filter_by(stream_id=stream_id).order_by(StreamQuarantineEvent.id).all()


def _enable_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.config.settings.GDC_SENSITIVE_DETECTION_ENABLED", True)
    monkeypatch.setattr("app.config.settings.GDC_SCHEMA_DRIFT_POLICY_ENABLED", True)


def _poll(db: Session, stream_id: int, items: list[dict[str, Any]]) -> _FakeWebhookSender:
    sender = _FakeWebhookSender()
    runner = _build_runner(poller=_FakePoller(response={"items": items}), webhook_sender=sender)
    runner.run(load_stream_context(db, stream_id), db=db)
    return sender


# --- F-1301 -----------------------------------------------------------------


def test_template_drafts_are_written_outside_the_release_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from app.templates.draft_storage import drafts_root
    from app.templates.registry import templates_root

    monkeypatch.setattr("app.config.settings.GDC_PLUGINS_DIR", str(tmp_path / "state" / "plugins"))
    root = drafts_root()
    assert root.is_dir()
    assert root == tmp_path / "state" / "template-drafts"
    assert templates_root() not in root.parents


# --- F-1309 -----------------------------------------------------------------


def test_release_hides_internal_metadata_and_logs_the_route_delivery(db_session: Session) -> None:
    fixture = _seed_stream_runtime(db_session)
    stream_id, route_id = fixture["stream_id"], fixture["route_ids"][0]
    row = StreamQuarantineEvent(
        stream_id=stream_id,
        route_id=route_id,
        quarantine_reason="policy:test",
        quarantine_source=QUARANTINE_SOURCE_POLICY,
        status=QUARANTINE_STATUS_QUARANTINED,
        protected_payload_json={"events": [{"id": "e1", "gdc_db_watermark": 7}]},
        metadata_json={},
    )
    db_session.add(row)
    db_session.commit()
    sender = _FakeWebhookSender()
    from app.destinations.adapters.registry import DestinationAdapterRegistry

    result = execute_quarantine_release(
        db_session, int(row.id), destination_registry=DestinationAdapterRegistry(webhook_sender=sender)
    )
    assert result["outcome"] == "released"
    assert [call["events"] for call in sender.calls] == [[{"id": "e1"}]]
    # The checkpoint still gets the watermark that the destination no longer sees.
    assert _checkpoint(db_session, stream_id)["last_processed_db_watermark"] == 7
    log = db_session.query(DeliveryLog).filter_by(stream_id=stream_id, stage="route_send_success").one()
    assert (log.route_id, log.destination_id, log.status) == (route_id, fixture["destination_ids"][0], "SUCCESS")


# --- F-1310 -----------------------------------------------------------------


def _quarantine_all(db: Session, stream_id: int) -> None:
    _configure_nickname_mapping(db, stream_id)
    _set_schema_drift_policy(db, stream_id, normal="quarantine", sensitive="auto_protect")
    _add_open_drift(db, stream_id, "$.user.nickname")


def test_discarded_events_are_not_quarantined_again_on_the_next_poll(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_drift(monkeypatch)
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    _quarantine_all(db_session, stream_id)
    items = [{"id": "evt-1", "user": {"nickname": "a"}, "message": "one"}]
    before = _checkpoint(db_session, stream_id)

    assert _poll(db_session, stream_id, items).calls == []
    (row,) = _held(db_session, stream_id)
    discard_quarantine_event(db_session, int(row.id))
    db_session.commit()
    assert _checkpoint(db_session, stream_id) == before  # Discard itself never moves the checkpoint.

    assert _poll(db_session, stream_id, items).calls == []
    rows = _held(db_session, stream_id)
    assert [item.status for item in rows] == [QUARANTINE_STATUS_DISCARDED]
    assert _checkpoint(db_session, stream_id) != before


def test_new_events_next_to_discarded_ones_are_still_quarantined(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_drift(monkeypatch)
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    _quarantine_all(db_session, stream_id)
    first = {"id": "evt-1", "user": {"nickname": "a"}, "message": "one"}
    second = {"id": "evt-2", "user": {"nickname": "b"}, "message": "two"}
    before = _checkpoint(db_session, stream_id)
    _poll(db_session, stream_id, [first])
    discard_quarantine_event(db_session, int(_held(db_session, stream_id)[0].id))
    db_session.commit()

    assert _poll(db_session, stream_id, [first, second]).calls == []
    rows = _held(db_session, stream_id)
    assert [item.status for item in rows] == [QUARANTINE_STATUS_DISCARDED, QUARANTINE_STATUS_QUARANTINED]
    assert [event["event_id"] for event in rows[1].protected_payload_json["events"]] == ["evt-2"]
    assert _checkpoint(db_session, stream_id) == before


def test_clean_events_next_to_discarded_ones_are_delivered(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable_drift(monkeypatch)
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    _quarantine_all(db_session, stream_id)
    held = {"id": "evt-1", "user": {"nickname": "a"}, "message": "one"}
    clean = {"id": "evt-2", "message": "two"}
    before = _checkpoint(db_session, stream_id)
    _poll(db_session, stream_id, [held])
    discard_quarantine_event(db_session, int(_held(db_session, stream_id)[0].id))
    _set_schema_drift_policy(db_session, stream_id, normal="pass_through", sensitive="auto_protect")
    db_session.commit()

    calls = _poll(db_session, stream_id, [held, clean]).calls
    assert [event["event_id"] for call in calls for event in call["events"]] == ["evt-2"]
    assert _checkpoint(db_session, stream_id) != before


def test_discard_on_one_route_does_not_hide_a_failed_send_on_another(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = _seed_stream_runtime(db_session, failure_policies=["LOG_AND_CONTINUE", "LOG_AND_CONTINUE"])
    stream_id, (held_route, failing_route) = fixture["stream_id"], fixture["route_ids"]
    stream = db_session.get(Stream, stream_id)
    stream.config_json = {
        **dict(stream.config_json or {}),
        "governance": {
            "route_overrides": [{"route_id": held_route, "enabled": True, "delivery_behavior": "quarantine"}]
        },
    }
    db_session.commit()
    failing_url = db_session.get(Destination, fixture["destination_ids"][1]).config_json["url"]
    items = [{"id": "evt-1", "message": "one"}]
    before = _checkpoint(db_session, stream_id)

    def _run() -> None:
        sender = _FakeWebhookSender(fail_urls={failing_url})
        runner = _build_runner(poller=_FakePoller(response={"items": items}), webhook_sender=sender)
        runner.run(load_stream_context(db_session, stream_id), db=db_session)

    _run()
    (row,) = _held(db_session, stream_id)
    discard_quarantine_event(db_session, int(row.id))
    db_session.commit()
    _run()
    assert _checkpoint(db_session, stream_id) == before
    assert [item.status for item in _held(db_session, stream_id)] == [QUARANTINE_STATUS_DISCARDED]


# --- F-1311 -----------------------------------------------------------------


def _add_second_stream(db: Session, seeded: dict[str, Any], *, url: str, enabled: bool = True) -> int:
    stream = Stream(
        connector_id=seeded["connector_id"],
        source_id=seeded["source_id"],
        name="second",
        stream_type="WEBHOOK_RECEIVER",
        config_json={},
        polling_interval=60,
        enabled=enabled,
        status="RUNNING",
        rate_limit_json={},
    )
    destination = Destination(
        name="second", destination_type="WEBHOOK_POST", config_json={"url": url}, rate_limit_json={}, enabled=True
    )
    db.add_all([stream, destination])
    db.flush()
    db.add(
        Route(
            stream_id=stream.id,
            destination_id=destination.id,
            enabled=True,
            failure_policy="LOG_AND_CONTINUE",
            formatter_config_json={},
            rate_limit_json={},
            status="ENABLED",
        )
    )
    db.add(Checkpoint(stream_id=stream.id, checkpoint_type="EVENT_ID", checkpoint_value_json={}))
    db.commit()
    return int(stream.id)


def _post(client: TestClient, key: str) -> Any:  # noqa: F811
    return client.post(
        f"/api/v1/ingest/webhook/{key}", json={"id": "w1", "message": "m"}, headers={"X-GDC-Webhook-Secret": "secret-1"}
    )


def test_every_enabled_stream_of_a_webhook_receiver_gets_the_payload(
    client: TestClient, db_session: Session, sent_webhook_batches: list[dict[str, Any]]  # noqa: F811
) -> None:
    seeded = _seed_webhook_stream(db_session, receiver_key="rx-two")
    second = _add_second_stream(db_session, seeded, url="https://receiver-second.example.com/events")
    response = _post(client, "rx-two")
    assert response.status_code == 200, response.text
    assert {call["config"]["url"] for call in sent_webhook_batches} == {
        "https://receiver-ok.example.com/events",
        "https://receiver-second.example.com/events",
    }
    body = response.json()
    assert body["delivery_status"] == "complete"
    assert [item["stream_id"] for item in body["summary"]["streams"]] == [seeded["stream_id"], second]
    assert body["delivery"]["delivered_route_count"] == 2


def test_stopping_the_first_stream_does_not_block_the_second(
    client: TestClient, db_session: Session, sent_webhook_batches: list[dict[str, Any]]  # noqa: F811
) -> None:
    seeded = _seed_webhook_stream(db_session, receiver_key="rx-stop", enabled_stream=False)
    _add_second_stream(db_session, seeded, url="https://receiver-second.example.com/events")
    assert _post(client, "rx-stop").status_code == 200
    assert [call["config"]["url"] for call in sent_webhook_batches] == ["https://receiver-second.example.com/events"]


# --- F-1312 / F-1313 --------------------------------------------------------


@pytest.mark.parametrize(
    ("policy", "action"),
    [("drop_field", "drop_field"), ("quarantine", "quarantine"), ("require_review", "require_review")],
)
def test_strict_sensitive_policy_covers_the_first_events(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, policy: str, action: str
) -> None:
    monkeypatch.setattr("app.config.settings.GDC_SCHEMA_DRIFT_POLICY_ENABLED", True)
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    result = apply_schema_drift_policy_to_batch(
        db_session,
        stream_id=stream_id,
        stream_config_json={"governance": {"schema_drift_policy": {"unknown_sensitive_field_policy": policy}}},
        field_mappings={"event_id": "$.id"},
        enrichment_json={},
        enriched_events=[{"event_id": "1", "ssn": "000-00-0001"}],
        detection_context=_ssn_context(stream_id),
    )
    assert result.batch_action == action
    assert [item.enriched_path for item in result.unknown_fields] == ["$.ssn"]


def test_acknowledge_does_not_switch_the_drift_policy_off(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.schema_observation.operator_workflow import acknowledge_field_drift

    _enable_drift(monkeypatch)
    stream_id = _seed_stream_runtime(db_session)["stream_id"]
    _configure_nickname_mapping(db_session, stream_id)
    _set_schema_drift_policy(db_session, stream_id, normal="quarantine", sensitive="auto_protect")
    finding = _add_open_drift(db_session, stream_id, "$.user.nickname")
    acknowledge_field_drift(db_session, stream_id=stream_id, finding_id=int(finding.id), actor_username="op")
    db_session.commit()

    sender = _poll(db_session, stream_id, [{"id": "evt-1", "user": {"nickname": "a"}, "message": "m"}])
    assert sender.calls == []
    assert len(_held(db_session, stream_id)) == 1


# --- F-1314 -----------------------------------------------------------------


def test_require_review_holds_pushed_events_for_the_operator(
    client: TestClient,  # noqa: F811
    db_session: Session,
    sent_webhook_batches: list[dict[str, Any]],  # noqa: F811
) -> None:
    seeded = _seed_webhook_stream(db_session, receiver_key="rx-review")
    stream = db_session.get(Stream, seeded["stream_id"])
    stream.config_json = {
        "governance": {
            "route_overrides": [
                {"route_id": seeded["route_ids"][0], "enabled": True, "delivery_behavior": "require_review"}
            ]
        }
    }
    db_session.commit()
    body = _post(client, "rx-review").json()
    assert sent_webhook_batches == []
    assert body["delivery_status"] == "held"
    assert body["delivery"]["resend_not_needed"] is True
    (row,) = _held(db_session, seeded["stream_id"])
    assert row.status == QUARANTINE_STATUS_QUARANTINED
    assert row.quarantine_reason.startswith("policy:require_review:")
    assert [event["event_id"] for event in row.protected_payload_json["events"]] == ["w1"]

    released = execute_quarantine_release(db_session, int(row.id), update_checkpoint=False)
    assert released["outcome"] == "released"
    assert len(sent_webhook_batches) == 1


# --- F-1316 -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (paramiko.ssh_exception.NoValidConnectionsError({("127.0.0.1", 22222): OSError(111, "refused")}), "127.0.0.1:22222"),
        (paramiko.AuthenticationException("no"), "rejected the credentials"),
        (EOFError(), "EOFError"),
    ],
)
def test_remote_file_connection_errors_are_source_failures(
    monkeypatch: pytest.MonkeyPatch, error: Exception, text: str
) -> None:
    from app.runtime.errors import SourceFetchError
    from app.sources.adapters import remote_file_polling

    def _fail(_config: dict[str, Any]) -> None:
        raise error

    monkeypatch.setattr(remote_file_polling, "open_ssh_client", _fail)
    with pytest.raises(SourceFetchError) as caught:
        remote_file_polling.RemoteFilePollingAdapter().fetch(
            {"host": "127.0.0.1", "port": 22222, "username": "u", "password": "p"}, {"remote_directory": "/in"}, None
        )
    assert text in str(caught.value)


# --- F-1307 / F-1315 / F-1318 -----------------------------------------------


def test_config_version_names_the_request_actor(db_session: Session) -> None:
    from types import SimpleNamespace

    from app.audit.actor_context import publish_request_actor
    from app.platform_admin.journal import record_config_version
    from app.platform_admin.models import PlatformConfigVersion

    def _record(username: str | None) -> str:
        publish_request_actor(SimpleNamespace(state=SimpleNamespace(auth=SimpleNamespace(username=username))))
        version = record_config_version(db_session, entity_type="ROUTE_CONFIG", entity_id=1)
        return str(db_session.query(PlatformConfigVersion).filter_by(version=version).one().changed_by)

    try:
        assert _record("alice") == "alice"
        assert _record(None) == "system"
    finally:
        publish_request_actor(None)


@pytest.mark.parametrize("url", ["notaurl", "http://hooks.example.com/x", "https://user:pw@hooks.example.com/"])
def test_notification_webhook_url_is_validated_on_save(url: str) -> None:
    from pydantic import ValidationError

    from app.governance_notifications.schemas import GovernanceNotificationConfigUpdateRequest as Update

    with pytest.raises(ValidationError):
        Update(webhook_url=url)
    assert Update(webhook_url=" https://hooks.example.com/x ").webhook_url == "https://hooks.example.com/x"
    assert Update(webhook_url="").webhook_url is None


def test_route_name_survives_export(db_session: Session) -> None:
    from app.backup.export_builder import _route_dict

    fixture = _seed_stream_runtime(db_session)
    route = db_session.get(Route, fixture["route_ids"][0])
    route.name, route.description = "mtls-route", "to the SOC"
    exported = _route_dict(route)
    assert (exported["name"], exported["description"]) == ("mtls-route", "to the SOC")


# --- F-1303 / F-1319 / F-1320 ------------------------------------------------


def test_reviewing_the_current_revision_says_so(client: TestClient, db_session: Session) -> None:  # noqa: F811
    from app.platform_admin.config_entity_snapshots import serialize_route_config
    from app.platform_admin.journal import record_config_version
    from app.platform_admin.models import PlatformConfigVersion

    route = db_session.get(Route, _seed_stream_runtime(db_session)["route_ids"][0])
    snapshot = serialize_route_config(route)
    version = record_config_version(
        db_session, entity_type="ROUTE_CONFIG", entity_id=int(route.id), snapshot_before=snapshot, snapshot_after=snapshot
    )
    db_session.commit()
    row_id = db_session.query(PlatformConfigVersion).filter_by(version=version).one().id
    response = client.get(
        f"/api/v1/admin/config-versions/{row_id}/safe-rollback-preview",
        params={"expected_version": version, "target": "after"},
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error_code"] == "CONFIG_REVISION_IS_CURRENT"


def test_https_settings_report_the_listener_nginx_really_serves(
    client: TestClient, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    state = {"http_port": 28080, "https_port": 28443, "tls_enabled": True, "redirect_http_to_https": True, "tls_active": True}
    monkeypatch.setattr("app.platform_admin.router.active_listener_state", lambda: state)
    body = client.get("/api/v1/admin/https-settings").json()
    assert body["https_listener_active"] is True
    assert body["redirect_http_to_https_effective"] is True


def test_successful_replay_counts_as_the_latest_route_delivery(db_session: Session) -> None:
    from app.destinations.adapters.registry import DestinationAdapterRegistry
    from app.replay.models import StreamReplayEvent
    from app.replay.service import execute_replay_event

    fixture = _seed_stream_runtime(db_session)
    stream_id, route_id = fixture["stream_id"], fixture["route_ids"][0]
    url = db_session.get(Destination, fixture["destination_ids"][0]).config_json["url"]
    runner = _build_runner(
        poller=_FakePoller(response={"items": [{"id": "evt-1", "message": "m"}]}),
        webhook_sender=_FakeWebhookSender(fail_urls={url}),
    )
    runner.run(load_stream_context(db_session, stream_id), db=db_session)
    job = db_session.query(StreamReplayEvent).filter_by(stream_id=stream_id).one()
    execute_replay_event(
        db_session, int(job.id), destination_registry=DestinationAdapterRegistry(webhook_sender=_FakeWebhookSender())
    )
    outcomes = (
        db_session.query(DeliveryLog)
        .filter(DeliveryLog.route_id == route_id, DeliveryLog.stage.in_(["route_send_failed", "route_send_success"]))
        .order_by(DeliveryLog.id)
        .all()
    )
    assert [row.stage for row in outcomes][-1] == "route_send_success"
