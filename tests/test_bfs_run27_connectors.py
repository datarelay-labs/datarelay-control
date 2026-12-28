"""Regression tests for the connector findings of BFS run 27."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.connectors.models import Connector
from app.connectors.operations_service import merge_operational_config, run_connector_auth_check_and_persist
from app.connectors.session_login_http import build_session_login_request_parts
from app.database import get_db, get_db_read_bounded
from app.main import app
from app.sources.models import Source
from app.sources.remote_file_probe import describe_remote_directory_failure
from app.streams.models import Stream
from tests.config_mutation_test_helpers import put_connector


@pytest.fixture
def client(db_session: Session) -> Iterator[TestClient]:
    def _override() -> Iterator[Session]:
        yield db_session

    app.dependency_overrides[get_db] = _override
    app.dependency_overrides[get_db_read_bounded] = _override
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _create(client: TestClient) -> int:
    res = client.post(
        "/api/v1/connectors/",
        json={
            "name": "run27 health interval",
            "base_url": "https://api.example.test",
            "auth_type": "bearer",
            "bearer_token": "tok",
            "auth_health_check_interval": "15m",
        },
    )
    assert res.status_code == 201, res.text
    return int(res.json()["id"])


def _source(db: Session, connector_id: int) -> Source:
    db.expire_all()
    return db.query(Source).filter(Source.connector_id == connector_id).one()


def test_update_without_the_health_interval_keeps_it(client: TestClient, db_session: Session) -> None:
    cid = _create(client)
    source = _source(db_session, cid)
    source.config_json = merge_operational_config(source.config_json, {"last_auth_check_status": "success"})
    db_session.commit()

    res = put_connector(client, cid, {"description": "only the description"})
    assert res.status_code == 200, res.text
    assert res.json()["auth_health_check_interval"] == "15m"
    assert res.json()["last_auth_check_status"] == "success"

    res = put_connector(client, cid, {"base_url": "https://other.example.test"})
    assert res.json()["auth_health_check_interval"] == "15m"
    assert res.json()["last_auth_check_status"] is None  # measured on the old address

    res = put_connector(client, cid, {"auth_health_check_interval": "disabled"})
    assert res.json()["auth_health_check_interval"] == "disabled"


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Content-Type": "application/json", "Accept": "application/json"}, "application/x-www-form-urlencoded"),
        ({"content-type": "application/json; charset=utf-8"}, "application/x-www-form-urlencoded"),
        ({}, "application/x-www-form-urlencoded"),
        (
            {"content-type": "application/x-www-form-urlencoded; charset=UTF-8"},
            "application/x-www-form-urlencoded; charset=UTF-8",
        ),
    ],
)
def test_form_login_is_not_labelled_json(headers: dict[str, str], expected: str) -> None:
    auth = {
        "login_path": "/login",
        "login_username": "u",
        "login_password": "p",
        "login_body_mode": "form_urlencoded",
        "login_headers": headers,
    }
    _m, _u, sent, _kw, _mode, _w = build_session_login_request_parts(auth, "https://host.example")
    assert [v for k, v in sent.items() if k.lower() == "content-type"] == [expected]


@pytest.mark.parametrize("stream_directory", [None, "upload/run27"])
def test_saved_remote_file_connector_can_be_tested(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch, stream_directory: str | None
) -> None:
    connector = Connector(name="run27 sftp", status="STOPPED")
    db_session.add(connector)
    db_session.flush()
    source = Source(
        connector_id=connector.id,
        source_type="REMOTE_FILE_POLLING",
        config_json={"host": "sftp.example.test", "port": 22, "username": "u", "password": "p"},
        auth_json={"auth_type": "no_auth"},
        enabled=True,
    )
    db_session.add(source)
    db_session.flush()
    if stream_directory:
        db_session.add(
            Stream(
                connector_id=connector.id,
                source_id=source.id,
                name="run27 files",
                stream_type="REMOTE_FILE_POLLING",
                config_json={"remote_directory": stream_directory, "file_pattern": "*.ndjson"},
                polling_interval=60,
                enabled=False,
                status="STOPPED",
                rate_limit_json={},
            )
        )
    db_session.commit()
    seen: list[dict[str, Any]] = []

    def _probe(_cfg: dict[str, Any], stream_cfg: dict[str, Any]) -> dict[str, Any]:
        seen.append(stream_cfg)
        return {"ok": True, "message": "ok", "ssh_reachable": True, "ssh_auth_ok": True, "sftp_available": True}

    monkeypatch.setattr("app.runtime.preview_service.probe_remote_file_source", _probe)
    result = run_connector_auth_check_and_persist(int(connector.id))
    assert result.success is True
    assert seen[0]["remote_directory"] == (stream_directory or ".")


def test_directory_failures_use_plain_words() -> None:
    text = describe_remote_directory_failure(FileNotFoundError(2, "No such file"), "upload/nowhere")
    assert "upload/nowhere does not exist" in text
    assert "FileNotFoundError" not in text
