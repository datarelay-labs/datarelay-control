"""Regression tests for the destination findings of BFS run 27."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.database import get_db, utcnow
from app.destinations.models import Destination
from app.main import app

URL = "https://hook.example/ingest"
MASK = "********"


@pytest.fixture
def client(db_session: Session) -> Iterator[TestClient]:
    def _override() -> Iterator[Session]:
        yield db_session

    app.dependency_overrides[get_db] = _override
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def hook(db_session: Session) -> Destination:
    row = Destination(
        name="run27 hook",
        destination_type="WEBHOOK_POST",
        config_json={"url": URL, "headers": {"Authorization": "Bearer real-secret"}},
        rate_limit_json={},
        enabled=True,
        last_connectivity_test_at=utcnow(),
        last_connectivity_test_success=True,
        last_connectivity_test_latency_ms=1.0,
        last_connectivity_test_message="HTTP 200",
    )
    db_session.add(row)
    db_session.commit()
    db_session.refresh(row)
    return row


@pytest.fixture
def probed(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def _probe(_type: str, config: dict[str, Any]) -> dict[str, Any]:
        seen.append(config)
        return {"success": True, "latency_ms": 1.0, "message": "HTTP 200", "tested_at": utcnow().isoformat()}

    monkeypatch.setattr("app.destinations.router.run_destination_connectivity_probe", _probe)
    return seen


def _preview(client: TestClient, url: str, destination_id: int | None) -> dict[str, Any]:
    res = client.post(
        "/api/v1/destinations/preview-test",
        json={
            "name": "x",
            "destination_type": "WEBHOOK_POST",
            "config_json": {"url": url, "headers": {"Authorization": MASK, "X-New": "typed"}},
            "destination_id": destination_id,
        },
    )
    assert res.status_code == 200, res.text
    assert "real-secret" not in res.text
    return res.json()


def test_edit_page_test_uses_the_stored_header(client: TestClient, hook: Destination, probed: list[dict[str, Any]]) -> None:
    body = _preview(client, URL + "?changed=1", hook.id)
    assert probed[0]["headers"] == {"Authorization": "Bearer real-secret", "X-New": "typed"}
    assert "not sent" not in body["message"]


@pytest.mark.parametrize(
    "url", ["https://other.example/ingest", "http://hook.example/ingest", "https://hook.example:8443/ingest"]
)
def test_stored_header_never_goes_to_another_address(
    client: TestClient, hook: Destination, probed: list[dict[str, Any]], url: str
) -> None:
    body = _preview(client, url, hook.id)
    assert probed[0]["headers"] == {"X-New": "typed"}
    assert "not sent: Authorization" in body["message"]


def test_mask_is_never_sent_without_a_saved_destination(client: TestClient, probed: list[dict[str, Any]]) -> None:
    body = _preview(client, URL, None)
    assert probed[0]["headers"] == {"X-New": "typed"}
    assert "not sent: Authorization" in body["message"]


def test_connectivity_verdict_is_dropped_only_when_the_connection_changes(client: TestClient, hook: Destination) -> None:
    def _put(**changes: Any) -> dict[str, Any]:
        current = client.get(f"/api/v1/destinations/{hook.id}").json()
        res = client.put(
            f"/api/v1/destinations/{hook.id}", json={"expected_updated_at": current["updated_at"], **changes}
        )
        assert res.status_code == 200, res.text
        return res.json()

    same = _put(name="run27 renamed", config_json={"url": URL, "headers": {"Authorization": MASK}})
    assert same["last_connectivity_test_success"] is True

    changed = _put(config_json={"url": "https://other.example/", "headers": {"Authorization": MASK}})
    assert changed["last_connectivity_test_success"] is None
    assert changed["last_connectivity_test_at"] is None
