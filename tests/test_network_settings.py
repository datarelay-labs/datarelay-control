from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.database import get_db
from app.main import app
from app.platform_admin.models import PlatformAuditEvent, PlatformNetworkConfig
from app.platform_admin.native_nginx_dispatch import NativeApplyOutcome
from app.platform_admin.network_config import (
    NetworkPortValidationError,
    read_platform_env_ports,
    validate_network_ports,
)
from app.platform_admin.repository import get_https_config_row, get_network_config_row

ROOT = Path(__file__).resolve().parents[1]
ENV_TEXT = "GDC_HTTP_PORT=18080\nGDC_HTTPS_PORT=18443\n"


@pytest.fixture
def client(db_session: Session) -> TestClient:
    def _override_db() -> Any:
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture(autouse=True)
def isolate_platform_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(ENV_TEXT, encoding="utf-8")
    monkeypatch.setattr("app.platform_admin.network_config.PLATFORM_ENV_PATH", env_path)
    monkeypatch.setattr("app.config.settings.GDC_PLATFORM_ENV_PATH", "", raising=False)
    # No native nginx apply queue unless a test fakes the dispatch.
    monkeypatch.setattr(
        "app.config.settings.GDC_NATIVE_NGINX_REQUEST_DIR", str(tmp_path / "no-queue" / "requests"), raising=False
    )
    monkeypatch.setattr("app.config.settings.GDC_HTTP_PORT", 18080, raising=False)
    monkeypatch.setattr("app.config.settings.GDC_HTTPS_PORT", 18443, raising=False)


def test_validate_network_ports_accepts_defaults() -> None:
    cfg = validate_network_ports("18080", "18443")
    assert cfg.http_port == 18080
    assert cfg.https_port == 18443


@pytest.mark.parametrize(
    ("http_port", "https_port", "message"),
    [
        ("abc", "18443", "numeric TCP port"),
        ("0", "18443", "between 1 and 65535"),
        ("18080", "18080", "cannot be identical"),
        ("8000", "18443", "reserved platform service port"),
    ],
)
def test_validate_network_ports_rejects_invalid_values(http_port: str, https_port: str, message: str) -> None:
    with pytest.raises(NetworkPortValidationError, match=message):
        validate_network_ports(http_port, https_port)


def test_network_settings_row_defaults(db_session: Session) -> None:
    row = get_network_config_row(db_session)
    assert row.id == 1
    assert isinstance(row, PlatformNetworkConfig)
    assert row.http_port == 18080
    assert row.https_port == 18443


def _use_missing_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.platform_admin.network_config.PLATFORM_ENV_PATH", tmp_path / "missing.env")


def _fake_native_apply(monkeypatch: pytest.MonkeyPatch, outcome: NativeApplyOutcome) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def fake(**kwargs: Any) -> NativeApplyOutcome:
        calls.append(kwargs)
        return outcome

    monkeypatch.setattr("app.platform_admin.router.request_native_nginx_apply", fake)
    return calls


def _last_apply_audit(db_session: Session) -> PlatformAuditEvent:
    db_session.expire_all()
    rows = (
        db_session.query(PlatformAuditEvent)
        .filter(PlatformAuditEvent.action == "NETWORK_SETTINGS_APPLY_NATIVE_NGINX")
        .order_by(PlatformAuditEvent.id.desc())
        .all()
    )
    assert rows, "missing NETWORK_SETTINGS_APPLY_NATIVE_NGINX audit event"
    return rows[0]


def test_network_settings_api_read_and_update(
    client: TestClient, db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_missing_env_file(tmp_path, monkeypatch)
    get_network_config_row(db_session)
    db_session.commit()

    r = client.get("/api/v1/admin/network-settings")
    assert r.status_code == 200
    assert r.json()["restart_required"] is False
    assert r.json()["env_example"] == {"GDC_HTTP_PORT": "18080", "GDC_HTTPS_PORT": "18443"}
    assert set(r.json()) == {"http_port", "https_port", "env_example", "restart_required"}

    r2 = client.put("/api/v1/admin/network-settings", json={"http_port": 19080, "https_port": 19443})
    assert r2.status_code == 200
    body = r2.json()
    assert body["http_port"] == 19080
    assert body["https_port"] == 19443
    assert body["restart_required"] is True
    assert body["env_example"] == {"GDC_HTTP_PORT": "19080", "GDC_HTTPS_PORT": "19443"}
    assert set(body) == {"http_port", "https_port", "env_example", "restart_required", "message"}


@pytest.mark.parametrize(
    ("http_port", "https_port"),
    [
        (18080, 18443),
        (18443, 18080),
    ],
)
def test_network_settings_api_preserves_explicit_http_https_contract(
    client: TestClient,
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    http_port: int,
    https_port: int,
) -> None:
    _use_missing_env_file(tmp_path, monkeypatch)
    get_network_config_row(db_session)
    db_session.commit()

    save = client.put("/api/v1/admin/network-settings", json={"http_port": http_port, "https_port": https_port})
    read = client.get("/api/v1/admin/network-settings")

    assert save.status_code == 200
    assert read.status_code == 200
    for body in (save.json(), read.json()):
        assert body["http_port"] == http_port
        assert body["https_port"] == https_port
        assert body["env_example"] == {
            "GDC_HTTP_PORT": str(http_port),
            "GDC_HTTPS_PORT": str(https_port),
        }

    db_session.expire_all()
    row = get_network_config_row(db_session)
    assert row.http_port == http_port
    assert row.https_port == https_port


def test_network_settings_api_read_prefers_runtime_env_ports(client: TestClient, db_session: Session) -> None:
    row = get_network_config_row(db_session)
    row.http_port = 18443
    row.https_port = 18080
    db_session.commit()

    r = client.get("/api/v1/admin/network-settings")

    assert r.status_code == 200
    body = r.json()
    assert body["http_port"] == 18080
    assert body["https_port"] == 18443
    assert body["env_example"] == {"GDC_HTTP_PORT": "18080", "GDC_HTTPS_PORT": "18443"}


def test_read_platform_env_ports_is_read_only(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    original = "DATABASE_URL=postgresql://example\nGDC_HTTP_PORT=19080\nSECRET_KEY=keep-me\nGDC_HTTPS_PORT=19443\n"
    env_path.write_text(original, encoding="utf-8")

    cfg = read_platform_env_ports(env_path=env_path)

    assert cfg is not None
    assert (cfg.http_port, cfg.https_port) == (19080, 19443)
    assert env_path.read_text(encoding="utf-8") == original
    assert list(tmp_path.iterdir()) == [env_path]


def test_network_settings_api_stores_ports_in_database_only(
    client: TestClient, db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_path = tmp_path / ".env"
    original = "KEEP_THIS=value\nGDC_HTTP_PORT=18080\nGDC_HTTPS_PORT=18443\n"
    env_path.write_text(original, encoding="utf-8")
    monkeypatch.setattr("app.platform_admin.network_config.PLATFORM_ENV_PATH", env_path)

    get_network_config_row(db_session)
    db_session.commit()
    r = client.put("/api/v1/admin/network-settings", json={"http_port": 19080, "https_port": 19443})

    assert r.status_code == 200
    assert r.json()["restart_required"] is True
    assert env_path.read_text(encoding="utf-8") == original
    assert list(tmp_path.glob(".env.bak-*")) == []
    db_session.expire_all()
    row = get_network_config_row(db_session)
    assert (row.http_port, row.https_port) == (19080, 19443)
    audit = (
        db_session.query(PlatformAuditEvent)
        .filter(PlatformAuditEvent.action == "NETWORK_SETTINGS_UPDATED")
        .order_by(PlatformAuditEvent.id.desc())
        .first()
    )
    assert audit is not None
    assert "env_path" not in audit.details_json
    assert audit.details_json["http_port"] == 19080


def test_network_settings_api_rejects_duplicate_ports(client: TestClient, db_session: Session) -> None:
    get_network_config_row(db_session)
    db_session.commit()

    r = client.put("/api/v1/admin/network-settings", json={"http_port": 19080, "https_port": 19080})
    assert r.status_code == 422
    assert r.json()["detail"]["error_code"] == "NETWORK_PORT_INVALID"


def test_network_settings_apply_without_native_queue_is_unavailable(
    client: TestClient, db_session: Session
) -> None:
    get_network_config_row(db_session)
    db_session.commit()

    r = client.post("/api/v1/admin/network-settings/apply")

    assert r.status_code == 200
    body = r.json()
    assert body["success"] is False
    assert body["status"] == "unavailable"
    assert body["request_id"] is None
    for legacy in ("command", "stdout", "stderr", "exit_code"):
        assert legacy not in body
    db_session.expire_all()
    https_row = get_https_config_row(db_session)
    assert https_row.proxy_last_reload_ok is False
    assert (https_row.proxy_last_reload_detail or "").startswith("unavailable:")
    assert https_row.proxy_last_https_effective is None
    audit = _last_apply_audit(db_session)
    assert audit.details_json["status"] == "unavailable"


def test_network_settings_apply_applied_by_native_helper(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _fake_native_apply(
        monkeypatch,
        NativeApplyOutcome("applied", "req-applied", False, "applied", "nginx: configuration file test is successful"),
    )
    https_row = get_https_config_row(db_session)
    https_row.enabled = False
    https_row.proxy_last_https_effective = True
    get_network_config_row(db_session)
    db_session.commit()

    r = client.post("/api/v1/admin/network-settings/apply")

    assert r.status_code == 200
    body = r.json()
    assert body["success"] is True
    assert body["status"] == "applied"
    assert body["request_id"] == "req-applied"
    assert body["nginx_test_output"] == "nginx: configuration file test is successful"
    assert "Listener settings applied" in body["message"]
    assert calls == [{"tls_enabled": False, "redirect_http_to_https": False, "http_port": 18080, "https_port": 18443}]
    db_session.expire_all()
    row = get_https_config_row(db_session)
    assert row.enabled is False
    assert row.proxy_last_reload_ok is True
    assert row.proxy_last_https_effective is False
    assert row.proxy_last_reload_at is not None
    audit = _last_apply_audit(db_session)
    assert audit.details_json["status"] == "applied"
    assert audit.details_json["request_id"] == "req-applied"
    assert audit.details_json["https_effective"] is False


def test_network_settings_apply_pending_result(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_native_apply(monkeypatch, NativeApplyOutcome("pending", "req-pending", False, "queued"))
    get_network_config_row(db_session)
    db_session.commit()

    r = client.post("/api/v1/admin/network-settings/apply")

    assert r.status_code == 200
    body = r.json()
    assert body["success"] is False
    assert body["status"] == "pending"
    assert body["request_id"] == "req-pending"
    assert "queued" in body["message"]
    db_session.expire_all()
    row = get_https_config_row(db_session)
    assert row.proxy_last_reload_ok is None
    assert row.proxy_last_https_effective is None
    assert (row.proxy_last_reload_detail or "").startswith("pending:")
    assert _last_apply_audit(db_session).details_json["status"] == "pending"


def test_network_settings_apply_failed_result(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_native_apply(
        monkeypatch, NativeApplyOutcome("failed", "req-failed", False, "nginx -t rejected the config", "emerg: bad")
    )
    get_network_config_row(db_session)
    db_session.commit()

    r = client.post("/api/v1/admin/network-settings/apply")

    assert r.status_code == 200
    body = r.json()
    assert body["success"] is False
    assert body["status"] == "failed"
    assert body["message"] == "nginx -t rejected the config"
    assert body["nginx_test_output"] == "emerg: bad"
    db_session.expire_all()
    row = get_https_config_row(db_session)
    assert row.proxy_last_reload_ok is False
    assert row.proxy_last_https_effective is None
    assert _last_apply_audit(db_session).details_json["status"] == "failed"


def test_network_settings_apply_uses_saved_ports_including_crossed_mapping(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _fake_native_apply(monkeypatch, NativeApplyOutcome("applied", "req-x", False, "applied"))
    row = get_network_config_row(db_session)
    row.http_port = 18443
    row.https_port = 18080
    db_session.commit()

    r = client.post("/api/v1/admin/network-settings/apply")

    assert r.status_code == 200
    assert len(calls) == 1
    assert calls[0]["http_port"] == 18443
    assert calls[0]["https_port"] == 18080
    audit = _last_apply_audit(db_session)
    assert audit.details_json["http_port"] == 18443
    assert audit.details_json["https_port"] == 18080


def test_network_settings_apply_endpoint_is_admin_only(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.settings.AUTH_DEV_HEADER_TRUST", True, raising=False)
    _fake_native_apply(monkeypatch, NativeApplyOutcome("applied", "req-admin", False, "applied"))

    forbidden = client.post("/api/v1/admin/network-settings/apply", headers={"X-GDC-Role": "OPERATOR"})
    assert forbidden.status_code == 403

    ok = client.post("/api/v1/admin/network-settings/apply", headers={"X-GDC-Role": "ADMINISTRATOR"})
    assert ok.status_code == 200
    body = ok.json()
    assert body["success"] is True
    assert body["status"] == "applied"


def test_port_change_alone_does_not_enable_https(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _fake_native_apply(monkeypatch, NativeApplyOutcome("applied", "req-ports", False, "applied"))
    https_row = get_https_config_row(db_session)
    https_row.enabled = False
    db_session.commit()

    save = client.put("/api/v1/admin/network-settings", json={"http_port": 19080, "https_port": 19443})
    apply = client.post("/api/v1/admin/network-settings/apply")

    assert save.status_code == 200
    assert apply.status_code == 200
    assert calls == [{"tls_enabled": False, "redirect_http_to_https": False, "http_port": 19080, "https_port": 19443}]
    db_session.expire_all()
    assert get_https_config_row(db_session).enabled is False


def test_network_settings_api_rejects_reserved_port(client: TestClient, db_session: Session) -> None:
    get_network_config_row(db_session)
    db_session.commit()

    r = client.put("/api/v1/admin/network-settings", json={"http_port": 8000, "https_port": 19443})
    assert r.status_code == 422
    assert r.json()["detail"]["error_code"] == "NETWORK_PORT_INVALID"
