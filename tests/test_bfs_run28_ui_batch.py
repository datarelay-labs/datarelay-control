"""Regression tests for the connector, governance and import findings of BFS run 28."""

from __future__ import annotations

import socket
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.connectors.auth_execute import merge_vendor_access_into_target
from app.connectors.models import Connector
from app.database import get_db, get_db_read_bounded
from app.destinations.models import Destination
from app.main import app
from app.routes.models import Route
from app.runtime.preview_service import run_connector_auth_test
from app.runtime.schemas import ConnectorAuthTestRequest
from app.sources.models import Source
from app.streams.models import Stream
from tests.test_governance_audit_m19_3 import _create_quarantine
from tests.test_runtime_logs_page_endpoint import _seed_stream_two_routes

_MASK = "********"
_ENTER_AGAIN = "Enter the secret again to test a new address"


@pytest.fixture
def client(db_session: Session) -> TestClient:
    def _override() -> Any:
        yield db_session

    app.dependency_overrides[get_db] = _override
    app.dependency_overrides[get_db_read_bounded] = _override
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_db_read_bounded, None)


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


# --- F-2807 -------------------------------------------------------------------------------------------


def test_session_login_advanced_options_are_read_back_and_can_be_cleared(client: TestClient) -> None:
    advanced = {
        "preflight_enabled": True,
        "preflight_path": "/no-auth/events",
        "preflight_headers": {"X-Pre": "p1"},
        "login_query_params": {"state": "{{csrf_token}}"},
        "csrf_extract": {"enabled": True, "source": "body", "name": "csrf_token", "extraction_mode": "regex", "pattern": "x(.)"},
    }
    created = client.post(
        "/api/v1/connectors/",
        json={
            "name": "f2807",
            "base_url": "https://api.example",
            "auth_type": "session_login",
            "login_path": "/login",
            "login_username": "u",
            "login_password": "p",
            **advanced,
        },
    )
    assert created.status_code in (200, 201), created.text
    url = f"/api/v1/connectors/{created.json()['id']}"
    row = client.get(url).json()
    auth = row["auth"]
    assert {key: auth[key] for key in advanced} == advanced

    cleared = {
        "preflight_enabled": False,
        "preflight_path": "",
        "preflight_headers": {},
        "login_query_params": {},
        "csrf_extract": None,
    }
    guards = {"expected_updated_at": row["updated_at"], "expected_source_updated_at": row.get("source_updated_at")}
    saved = client.put(url, json={"auth_type": "session_login", "login_password": "", **cleared, **guards})
    assert saved.status_code == 200, saved.text
    auth = client.get(url).json()["auth"]
    assert auth["login_password_configured"] is True
    assert [bool(auth.get(key)) for key in cleared] == [False] * len(cleared)


# --- F-2808 -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("preflight", [False, True])
def test_a_login_host_that_does_not_answer_is_a_readable_result(client: TestClient, preflight: bool) -> None:
    host = f"127.0.0.1:{_closed_port()}"
    res = client.post(
        "/api/v1/runtime/api-test/connector-auth",
        json={
            "inline_flat_source": {
                "base_url": "https://api.example",
                "auth_type": "session_login",
                "login_url": f"http://{host}/login",
                "login_username": "u",
                "login_password": "p",
                "preflight_enabled": preflight,
                "preflight_url": f"http://{host}/pre",
            },
            "method": "GET",
            "test_path": "/",
        },
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["ok"], body["error_type"]) == (False, "network_error")
    assert f"The login host {host} could not be reached" in body["message"]


# --- F-2809 -------------------------------------------------------------------------------------------


def _test_draft(monkeypatch: pytest.MonkeyPatch, saved: dict[str, Any], draft: dict[str, Any], status: int = 404):
    sent: list[str] = []

    class _Client:
        cookies: dict[str, str] = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def request(self, method: str, url: str, **kwargs):  # noqa: ANN003
            sent.append(repr((url, kwargs)))
            return httpx.Response(status, request=httpx.Request(method, url), text="")

        def post(self, url: str, **kwargs):  # noqa: ANN003
            return self.request("POST", url, **kwargs)

    monkeypatch.setattr("app.runtime.preview_service.httpx.Client", lambda *a, **k: _Client())
    monkeypatch.setattr("app.runtime.preview_service._load_source_config_for_connector", lambda db, cid: dict(saved))
    request = ConnectorAuthTestRequest(connector_id=1, inline_flat_source=draft, method="GET", test_path="/probe")
    return run_connector_auth_test(request, MagicMock()), sent


_BASIC = {"base_url": "http://127.0.0.1:9", "auth_type": "basic", "basic_username": "u", "basic_password": "saved-pw"}
_OAUTH = {
    "base_url": "http://127.0.0.1:9",
    "auth_type": "oauth2_client_credentials",
    "oauth2_client_id": "id",
    "oauth2_client_secret": "saved-pw",
    "oauth2_token_url": "http://127.0.0.1:9/token",
}
_JWT = {
    "base_url": "http://127.0.0.1:9",
    "auth_type": "jwt_refresh_token",
    "refresh_token": "saved-pw",
    "token_url": "http://127.0.0.1:9/token",
}


@pytest.mark.parametrize(
    ("saved", "change"),
    [
        (_BASIC, {"base_url": "http://localhost:9", "basic_password": _MASK}),
        (_OAUTH, {"oauth2_token_url": "http://localhost:9/token", "oauth2_client_secret": _MASK}),
        (_JWT, {"token_url": "http://localhost:9/token", "refresh_token": _MASK}),
        (_JWT, {"token_url": "", "refresh_token": _MASK}),
    ],
)
def test_a_changed_address_asks_for_the_secret_again(
    monkeypatch: pytest.MonkeyPatch, saved: dict[str, Any], change: dict[str, Any]
) -> None:
    result, sent = _test_draft(monkeypatch, saved, {**saved, **change})
    assert result.ok is False
    assert _ENTER_AGAIN in result.message
    assert "saved-pw" not in repr(sent) + repr(result)


def test_the_hint_is_given_only_when_a_saved_secret_was_held_back(monkeypatch: pytest.MonkeyPatch) -> None:
    masked = {**_BASIC, "basic_password": _MASK}
    unchanged, sent = _test_draft(monkeypatch, _BASIC, masked)
    assert _ENTER_AGAIN not in unchanged.message and sent
    typed, _ = _test_draft(monkeypatch, _BASIC, {**masked, "base_url": "http://localhost:9", "basic_password": "typed"})
    assert _ENTER_AGAIN not in typed.message
    open_api, _ = _test_draft(monkeypatch, _BASIC, {"base_url": "http://localhost:9", "auth_type": "no_auth"})
    assert _ENTER_AGAIN not in open_api.message


# --- F-2811 -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "prefix", "expected"),
    [
        ("X-Token", "Tok", "Tok abc"),
        ("X-Token", "Bearer", "abc"),
        ("X-Token", "", "abc"),
        ("Authorization", "Tok", "Tok abc"),
        ("Authorization", "Bearer", "Bearer abc"),
    ],
)
def test_the_token_prefix_is_sent_in_a_header_of_its_own(name: str, prefix: str, expected: str) -> None:
    config = {
        "access_token_injection": "custom_header",
        "access_token_header_name": name,
        "access_token_header_prefix": prefix,
    }
    headers, _ = merge_vendor_access_into_target(config, "abc", {}, {})
    assert headers == {name: expected}


# --- F-2842 -------------------------------------------------------------------------------------------


def test_the_audit_list_says_how_many_events_it_leaves_out(client: TestClient, db_session: Session) -> None:
    stream_id = _seed_stream_two_routes(db_session)["stream_id"]
    for _ in range(3):
        _create_quarantine(db_session, stream_id=stream_id)
    db_session.commit()
    everything = client.get("/api/v1/governance/audit").json()
    assert everything["matched"] == everything["total"] == len(everything["events"]) >= 3
    cut = client.get("/api/v1/governance/audit?limit=2").json()
    assert len(cut["events"]) == cut["total"] == 2
    assert cut["matched"] == everything["total"]
    assert cut["matched_is_minimum"] is False


# --- F-2843 -------------------------------------------------------------------------------------------


def test_the_route_reports_the_overrides_set_in_route_processing(client: TestClient, db_session: Session) -> None:
    seeded = _seed_stream_two_routes(db_session)
    stream = db_session.get(Stream, seeded["stream_id"])
    route = {"route_id": seeded["route_a_id"], "enabled": True}
    stream.config_json = {
        **(stream.config_json or {}),
        "governance": {
            "route_overrides": [
                {**route, "classification_level": "INTERNAL"},
                {**route, "classification_level": "RESTRICTED"},
                {**route, "delivery_behavior": "quarantine"},
            ]
        },
    }
    db_session.commit()

    def effective(route_id: int, part: str) -> dict[str, Any]:
        return client.get(f"/api/v1/runtime/routes/{route_id}/{part}/effective").json()

    assert effective(seeded["route_a_id"], "classification")["override_level"] == "RESTRICTED"
    assert effective(seeded["route_a_id"], "policy")["override_delivery_behavior"] == "quarantine"
    assert effective(seeded["route_b_id"], "classification")["override_level"] is None
    assert effective(seeded["route_b_id"], "policy")["override_delivery_behavior"] is None


# --- F-2848 -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        {"endpoint": "/events", "method": "GET", "event_array_path": "$.items"},
        {"endpoint": "/events", "method": "GET", "governance": {"route_overrides": []}},
    ],
)
def test_an_unchanged_export_of_a_stream_without_a_mapping_imports(
    client: TestClient, db_session: Session, config: dict[str, Any]
) -> None:
    connector = Connector(name="f2848", description=None, status="STOPPED")
    db_session.add(connector)
    db_session.flush()
    source = Source(
        connector_id=connector.id,
        source_type="HTTP_API_POLLING",
        config_json={"base_url": "https://v.example"},
        auth_json={"auth_type": "no_auth"},
        enabled=True,
    )
    destination = Destination(
        name="f2848-dest", destination_type="WEBHOOK_POST", config_json={"url": "https://r.example/h"}, rate_limit_json={}, enabled=True
    )
    db_session.add_all([source, destination])
    db_session.flush()
    stream = Stream(
        connector_id=connector.id,
        source_id=source.id,
        name="f2848-stream",
        stream_type="HTTP_API_POLLING",
        config_json=config,
        polling_interval=60,
        enabled=False,
        status="STOPPED",
        rate_limit_json={},
    )
    db_session.add(stream)
    db_session.flush()
    db_session.add(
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
    db_session.commit()

    bundle = client.get("/api/v1/backup/workspace/export").json()
    assert bundle["mappings"] == []
    preview = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
    assert not [c for c in preview["conflicts"] if "MAPPING" in c["code"]], preview["conflicts"]
    applied = client.post(
        "/api/v1/backup/import/apply",
        json={
            "bundle": bundle,
            "mode": "additive",
            "confirm": True,
            "preview_token": preview["preview_token"],
            "on_name_conflict": "rename",
        },
    )
    assert applied.status_code == 200, applied.text
    assert db_session.query(Stream).filter(Stream.name.like("f2848-stream%")).count() == 2
