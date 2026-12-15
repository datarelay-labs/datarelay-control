from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.checkpoints.models import Checkpoint
from app.classification.models import StreamClassificationRule
from app.protection.models import StreamPolicyRule, StreamProtectionRule
from app.connectors.models import Connector
from app.database import get_db
from app.destinations.models import Destination
from app.enrichments.models import Enrichment
from app.main import app
from app.mappings.models import Mapping
from app.route_classification.models import RouteClassificationRule
from app.route_policy.models import RoutePolicyRule
from app.route_protection.models import RouteProtectionRule
from app.route_transform.models import RouteEnrichment, RouteMapping
from app.routes.models import Route
from app.sources.models import Source
from app.streams.models import Stream


@pytest.fixture
def client(db_session: Session) -> TestClient:
    def _override_db() -> Any:
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)


def _seed_connector_graph(db: Session) -> dict[str, int]:
    c = Connector(name="backup-seed-connector", description=None, status="STOPPED")
    db.add(c)
    db.flush()
    s = Source(
        connector_id=c.id,
        source_type="HTTP_API_POLLING",
        config_json={"base_url": "https://vendor.example"},
        auth_json={"auth_type": "bearer", "bearer_token": "super-secret-token-xyz"},
        enabled=True,
    )
    db.add(s)
    db.flush()
    st = Stream(
        connector_id=c.id,
        source_id=s.id,
        name="backup-seed-stream",
        stream_type="HTTP_API_POLLING",
        config_json={"path": "/events"},
        polling_interval=120,
        enabled=True,
        status="RUNNING",
        rate_limit_json={},
    )
    db.add(st)
    db.flush()
    m = Mapping(
        stream_id=st.id,
        event_array_path="$.items",
        event_root_path=None,
        field_mappings_json={"a": {"source_json_path": "$.x", "output_field": "x"}},
        raw_payload_mode=None,
    )
    db.add(m)
    e = Enrichment(stream_id=st.id, enrichment_json={"vendor": "acme"}, override_policy="KEEP_EXISTING", enabled=True)
    db.add(e)
    cp = Checkpoint(
        stream_id=st.id,
        checkpoint_type="CUSTOM_FIELD",
        checkpoint_value_json={"cursor": "1", "access_token": "checkpoint-opaque-token-xyz"},
    )
    db.add(cp)
    d = Destination(
        name="backup-seed-dest",
        destination_type="WEBHOOK_POST",
        config_json={"url": "https://receiver.example/hook", "headers": {"X-Key": "dest-secret"}},
        rate_limit_json={},
        enabled=True,
    )
    db.add(d)
    db.flush()
    r = Route(
        stream_id=st.id,
        destination_id=d.id,
        enabled=True,
        failure_policy="LOG_AND_CONTINUE",
        formatter_config_json={"message_format": "json"},
        rate_limit_json={},
        status="ENABLED",
    )
    db.add(r)
    db.commit()
    db.refresh(c)
    db.refresh(st)
    db.refresh(d)
    return {"connector_id": int(c.id), "stream_id": int(st.id), "destination_id": int(d.id)}


def test_workspace_export_contains_entities(client: TestClient, db_session: Session) -> None:
    _seed_connector_graph(db_session)
    res = client.get("/api/v1/backup/workspace/export")
    assert res.status_code == 200
    data = res.json()
    assert data.get("version") == 2
    assert data.get("export_kind") == "workspace"
    assert len(data.get("connectors") or []) >= 1
    assert len(data.get("routes") or []) >= 1


def test_export_masks_secrets(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    res = client.get(f"/api/v1/backup/streams/{ids['stream_id']}/export?include_destinations=true")
    assert res.status_code == 200
    raw = res.text
    assert "super-secret-token-xyz" not in raw
    assert "dest-secret" not in raw
    assert "checkpoint-opaque-token-xyz" not in raw
    data = res.json()
    auth = (data.get("sources") or [{}])[0].get("auth_json") or {}
    assert auth.get("bearer_token") in (None, "", "********")
    checkpoints = data.get("checkpoints") or []
    assert checkpoints
    cp_val = checkpoints[0].get("checkpoint_value_json") or {}
    assert cp_val.get("access_token") == "********"
    assert cp_val.get("cursor") == "1"

def test_export_route_includes_destination_ref(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    data = client.get(
        f"/api/v1/backup/connectors/{ids['connector_id']}/export?include_destinations=true",
    ).json()
    routes = data.get("routes") or []
    assert routes
    row = routes[0]
    assert row.get("destination_id") == ids["destination_id"]
    assert row.get("destination_name") == "backup-seed-dest"
    ref = row.get("destination_ref") or {}
    assert ref.get("id") == ids["destination_id"]
    assert ref.get("name") == "backup-seed-dest"


def test_import_preview_and_additive_apply(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    bundle = client.get(
        f"/api/v1/backup/connectors/{ids['connector_id']}/export?include_destinations=true"
    ).json()
    prev = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"})
    assert prev.status_code == 200
    body = prev.json()
    assert body.get("ok") is True
    token = body.get("preview_token")
    assert token

    apply_res = client.post(
        "/api/v1/backup/import/apply",
        json={
            "bundle": bundle,
            "mode": "additive",
            "confirm": True,
            "preview_token": token,
            "on_name_conflict": "rename",  # E-124: the name already exists in this database
        },
    )
    assert apply_res.status_code == 200
    created = apply_res.json().get("created") or {}
    new_cids = created.get("connector_ids") or []
    assert len(new_cids) == 1
    new_connector = db_session.get(Connector, new_cids[0])
    assert new_connector is not None
    assert new_connector.name == "backup-seed-connector (2)"
    assert new_connector.status == "STOPPED"
    new_sids = created.get("stream_ids") or []
    assert new_sids
    new_stream = db_session.get(Stream, new_sids[0])
    assert new_stream is not None
    assert new_stream.enabled is False
    assert new_stream.status == "STOPPED"
    new_src_ids = created.get("source_ids") or []
    if new_src_ids:
        src = db_session.get(Source, new_src_ids[0])
        assert src is not None
        # F-210: the Source flag is restored as exported (no browser control can re-enable it);
        # the Stream stays disabled/STOPPED and is the safety gate.
        assert src.enabled is True


def test_import_preview_fails_on_missing_destination(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    bundle = client.get(f"/api/v1/backup/connectors/{ids['connector_id']}/export").json()
    for r in bundle.get("routes") or []:
        if isinstance(r, dict):
            r["destination_id"] = 999999
    prev = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"})
    assert prev.status_code == 200
    assert prev.json().get("ok") is False


def test_clone_connector_duplicates_graph(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    res = client.post(f"/api/v1/backup/connectors/{ids['connector_id']}/clone", json={"name_suffix": " (clone)"})
    assert res.status_code == 200
    data = res.json()
    new_id = data["connector_id"]
    assert new_id != ids["connector_id"]
    row = db_session.get(Connector, new_id)
    assert row is not None
    assert row.name.endswith("(clone)")
    streams = db_session.query(Stream).filter(Stream.connector_id == new_id).all()
    assert len(streams) == 1
    assert streams[0].enabled is False
    assert streams[0].status == "STOPPED"


def test_clone_stream_copies_routes(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    res = client.post(f"/api/v1/backup/streams/{ids['stream_id']}/clone", json={})
    assert res.status_code == 200
    new_sid = res.json()["stream_ids"][0]
    assert new_sid != ids["stream_id"]
    routes = db_session.query(Route).filter(Route.stream_id == new_sid).all()
    assert len(routes) == 1
    assert int(routes[0].destination_id) == ids["destination_id"]


def test_import_apply_requires_confirm_and_token(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    bundle = client.get(f"/api/v1/backup/connectors/{ids['connector_id']}/export").json()
    token = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()["preview_token"]
    bad = client.post(
        "/api/v1/backup/import/apply",
        json={"bundle": bundle, "mode": "additive", "confirm": True, "preview_token": "wrong"},
    )
    assert bad.status_code == 400
    no_confirm = client.post(
        "/api/v1/backup/import/apply",
        json={"bundle": bundle, "mode": "additive", "confirm": False, "preview_token": token},
    )
    assert no_confirm.status_code == 400


def test_export_integrity_reports_masking_ok(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    data = client.get(f"/api/v1/backup/streams/{ids['stream_id']}/export?include_destinations=true").json()
    integrity = data.get("export_integrity") or {}
    assert integrity.get("secrets_masked") is True
    assert integrity.get("webhook_headers_masked") is True
    assert integrity.get("deterministic_ordering_ok") is True
    assert integrity.get("issues") == []


def test_export_masks_preflight_authorization_header(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    src = db_session.query(Source).filter(Source.connector_id == ids["connector_id"]).one()
    merged = dict(src.auth_json or {})
    merged["preflight_headers"] = {"Authorization": "Bearer preflight-leaked-secret"}
    src.auth_json = merged
    db_session.commit()
    res = client.get(f"/api/v1/backup/streams/{ids['stream_id']}/export?include_destinations=true")
    raw = res.text
    assert "preflight-leaked-secret" not in raw
    data = res.json()
    hdrs = ((data.get("sources") or [{}])[0].get("auth_json") or {}).get("preflight_headers") or {}
    assert hdrs.get("Authorization") == "********"


def test_import_preview_dry_run_performs_no_writes(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    n_connectors = db_session.query(Connector).count()
    bundle = client.get(f"/api/v1/backup/connectors/{ids['connector_id']}/export").json()
    res = client.post(
        "/api/v1/backup/import/preview",
        json={"bundle": bundle, "mode": "additive", "dry_run": True},
    )
    assert res.status_code == 200
    assert db_session.query(Connector).count() == n_connectors


def test_import_preview_destination_name_collision_finding(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    bundle = client.get(
        f"/api/v1/backup/streams/{ids['stream_id']}/export?include_destinations=true",
    ).json()
    prev = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"})
    assert prev.status_code == 200
    body = prev.json()
    assert body.get("ok") is True
    codes = {f.get("code") for f in body.get("findings") or []}
    assert "DESTINATION_NAME_EXISTS" in codes
    assert body.get("classification_summary", {}).get("overwrite_candidate", 0) >= 1


def test_import_preview_blocked_duplicate_connector_names_in_bundle(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    bundle = client.get(f"/api/v1/backup/connectors/{ids['connector_id']}/export").json()
    first = bundle["connectors"][0]
    dup = dict(first)
    dup["id"] = int(first["id"]) + 100_000
    bundle["connectors"].append(dup)
    prev = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
    assert prev.get("ok") is False
    assert any(c.get("code") == "DUPLICATE_CONNECTOR_NAME_IN_BUNDLE" for c in prev.get("conflicts") or [])


def test_import_preview_blocked_duplicate_stream_names_in_bundle(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    bundle = client.get(f"/api/v1/backup/connectors/{ids['connector_id']}/export").json()
    st0 = bundle["streams"][0]
    twin = dict(st0)
    twin["id"] = int(st0["id"]) + 100_000
    bundle["streams"].append(twin)
    prev = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
    assert prev.get("ok") is False
    assert any(c.get("code") == "DUPLICATE_STREAM_NAME_IN_BUNDLE" for c in prev.get("conflicts") or [])


def test_import_preview_blocked_routes_without_mappings(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    bundle = client.get(f"/api/v1/backup/connectors/{ids['connector_id']}/export").json()
    bundle["mappings"] = []
    prev = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
    assert prev.get("ok") is False
    assert any(c.get("code") == "ROUTES_WITHOUT_MAPPINGS" for c in prev.get("conflicts") or [])


def test_import_preview_invalid_route_failure_policy(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    bundle = client.get(f"/api/v1/backup/connectors/{ids['connector_id']}/export").json()
    for r in bundle.get("routes") or []:
        if isinstance(r, dict):
            r["failure_policy"] = "NOT_A_REAL_POLICY"
    prev = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
    assert prev.get("ok") is False
    assert any(c.get("code") == "INVALID_ROUTE_FAILURE_POLICY" for c in prev.get("conflicts") or [])


def test_clone_stream_does_not_copy_checkpoint(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    assert db_session.query(Checkpoint).filter(Checkpoint.stream_id == ids["stream_id"]).count() == 1
    res = client.post(f"/api/v1/backup/streams/{ids['stream_id']}/clone", json={})
    new_sid = res.json()["stream_ids"][0]
    assert db_session.query(Checkpoint).filter(Checkpoint.stream_id == new_sid).count() == 0


def test_clone_connector_streams_have_no_checkpoints(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    res = client.post(f"/api/v1/backup/connectors/{ids['connector_id']}/clone", json={"name_suffix": " (clone)"})
    new_cid = res.json()["connector_id"]
    for st in db_session.query(Stream).filter(Stream.connector_id == new_cid).all():
        assert db_session.query(Checkpoint).filter(Checkpoint.stream_id == st.id).count() == 0


def test_full_restore_mode_rejected_on_preview_and_apply(client: TestClient, db_session: Session) -> None:
    """Retired destructive JSON full_restore must fail closed (never reinterpret as additive)."""
    ids = _seed_connector_graph(db_session)
    bundle = client.get("/api/v1/backup/workspace/export?include_destinations=true").json()
    connector_count_before = db_session.query(Connector).count()

    prev = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "full_restore"})
    assert prev.status_code == 400
    assert prev.json()["detail"]["error_code"] == "FULL_RESTORE_RETIRED"

    apply_res = client.post(
        "/api/v1/backup/import/apply",
        json={
            "bundle": bundle,
            "mode": "full_restore",
            "confirm": True,
            "confirm_destructive": True,
            "preview_token": "unused",
        },
    )
    assert apply_res.status_code == 400
    assert apply_res.json()["detail"]["error_code"] == "FULL_RESTORE_RETIRED"
    assert db_session.query(Connector).count() == connector_count_before
    assert db_session.get(Connector, ids["connector_id"]) is not None


def test_unsupported_import_mode_rejected(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    bundle = client.get(f"/api/v1/backup/connectors/{ids['connector_id']}/export").json()
    prev = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "replace"})
    assert prev.status_code == 400
    assert prev.json()["detail"]["error_code"] == "IMPORT_MODE_UNSUPPORTED"


def test_additive_import_never_duplicates_silently_when_entities_exist(
    client: TestClient, db_session: Session
) -> None:
    """E-124: the former behaviour (a silent same-name duplicate) is retired."""

    ids = _seed_connector_graph(db_session)
    bundle = client.get(
        f"/api/v1/backup/connectors/{ids['connector_id']}/export?include_destinations=true"
    ).json()
    token = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()[
        "preview_token"
    ]
    payload = {"bundle": bundle, "mode": "additive", "confirm": True, "preview_token": token}
    refused = client.post("/api/v1/backup/import/apply", json=payload)
    assert refused.status_code == 409
    assert refused.json()["detail"]["error_code"] == "IMPORT_NAME_CONFLICT_UNRESOLVED"
    assert db_session.query(Connector).count() == 1
    renamed = client.post("/api/v1/backup/import/apply", json={**payload, "on_name_conflict": "rename"})
    assert renamed.status_code == 200
    assert db_session.query(Connector).count() == 2
    names = sorted(str(c.name) for c in db_session.query(Connector).all())
    assert names == ["backup-seed-connector", "backup-seed-connector (2)"]


def test_import_apply_idempotency_same_key_replays_without_recreate(
    client: TestClient, db_session: Session
) -> None:
    ids = _seed_connector_graph(db_session)
    bundle = client.get(
        f"/api/v1/backup/connectors/{ids['connector_id']}/export?include_destinations=true"
    ).json()
    token = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()[
        "preview_token"
    ]
    op_key = "op-import-apply-retry-1"
    first = client.post(
        "/api/v1/backup/import/apply",
        json={
            "bundle": bundle,
            "mode": "additive",
            "confirm": True,
            "preview_token": token,
            "idempotency_key": op_key,
            "on_name_conflict": "rename",
        },
    )
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["idempotent_replay"] is False
    assert first_body["idempotency_key"] == op_key
    created_streams = list(first_body["created"]["stream_ids"])
    connectors_after_first = db_session.query(Connector).count()

    # Timeout/retry simulation: client lost the first response and resends the same operation key.
    second = client.post(
        "/api/v1/backup/import/apply",
        json={
            "bundle": bundle,
            "mode": "additive",
            "confirm": True,
            "preview_token": token,
            "idempotency_key": op_key,
            "on_name_conflict": "rename",
        },
    )
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert second_body["idempotent_replay"] is True
    assert second_body["created"]["stream_ids"] == created_streams
    assert second_body["created"]["connector_ids"] == first_body["created"]["connector_ids"]
    assert db_session.query(Connector).count() == connectors_after_first


def test_import_apply_new_operation_same_bundle_creates_again_under_a_new_unique_name(
    client: TestClient, db_session: Session
) -> None:
    ids = _seed_connector_graph(db_session)
    bundle = client.get(
        f"/api/v1/backup/connectors/{ids['connector_id']}/export?include_destinations=true"
    ).json()
    token = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()[
        "preview_token"
    ]
    first = client.post(
        "/api/v1/backup/import/apply",
        json={
            "bundle": bundle,
            "mode": "additive",
            "confirm": True,
            "preview_token": token,
            "idempotency_key": "op-import-apply-A",
            "on_name_conflict": "rename",
        },
    )
    assert first.status_code == 200, first.text
    after_first = db_session.query(Connector).count()

    second = client.post(
        "/api/v1/backup/import/apply",
        json={
            "bundle": bundle,
            "mode": "additive",
            "confirm": True,
            "preview_token": token,
            "idempotency_key": "op-import-apply-B",
            "on_name_conflict": "rename",
        },
    )
    assert second.status_code == 200, second.text
    assert second.json()["idempotent_replay"] is False
    assert db_session.query(Connector).count() == after_first + 1
    assert second.json()["created"]["stream_ids"] != first.json()["created"]["stream_ids"]


def test_clone_stream_preserves_route_formatter_and_rate_limits(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    orig = db_session.query(Route).filter(Route.stream_id == ids["stream_id"]).one()
    res = client.post(f"/api/v1/backup/streams/{ids['stream_id']}/clone", json={})
    new_sid = res.json()["stream_ids"][0]
    cloned = db_session.query(Route).filter(Route.stream_id == new_sid).one()
    assert cloned.formatter_config_json == orig.formatter_config_json
    assert cloned.rate_limit_json == orig.rate_limit_json
    assert cloned.failure_policy == orig.failure_policy


def test_import_apply_never_binds_foreign_destination_ids(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defense in depth: unresolved route destination IDs must not fall back to local numeric IDs."""

    from app.backup import import_validator, service as backup_service
    from app.backup.schemas import ImportApplyRequest

    # Local destination that must never be silently selected by foreign export id 7.
    local = Destination(
        name="local-siem-b",
        destination_type="WEBHOOK_POST",
        config_json={"url": "https://local.example/hook"},
        rate_limit_json={},
        enabled=True,
    )
    db_session.add(local)
    db_session.flush()
    # Force known local id collision surface when possible.
    assert int(local.id) >= 1

    c = Connector(name="import-dest-safe-conn", description=None, status="STOPPED")
    db_session.add(c)
    db_session.flush()
    s = Source(
        connector_id=c.id,
        source_type="HTTP_API_POLLING",
        config_json={},
        auth_json={},
        enabled=True,
    )
    db_session.add(s)
    db_session.flush()
    st = Stream(
        connector_id=c.id,
        source_id=s.id,
        name="import-dest-safe-stream",
        stream_type="HTTP_API_POLLING",
        config_json={},
        polling_interval=60,
        enabled=False,
        status="STOPPED",
        rate_limit_json={},
    )
    db_session.add(st)
    db_session.commit()

    bundle = {
        "schema_version": 1,
        "connectors": [
            {"id": 101, "name": "bundle-conn", "description": None, "status": "STOPPED", "product_group": None}
        ],
        "sources": [
            {
                "id": 201,
                "connector_id": 101,
                "source_type": "HTTP_API_POLLING",
                "config_json": {},
                "auth_json": {},
                "enabled": True,
            }
        ],
        "streams": [
            {
                "id": 301,
                "connector_id": 101,
                "source_id": 201,
                "name": "bundle-stream",
                "stream_type": "HTTP_API_POLLING",
                "config_json": {},
                "polling_interval": 60,
                "enabled": False,
                "status": "STOPPED",
                "rate_limit_json": {},
            }
        ],
        "mappings": [
            {
                "stream_id": 301,
                "event_array_path": "$.items",
                "event_root_path": None,
                "field_mappings_json": {},
                "raw_payload_mode": None,
            }
        ],
        "enrichments": [],
        "destinations": [],
        "routes": [
            {
                "id": 401,
                "stream_id": 301,
                "destination_id": int(local.id),
                "enabled": True,
                "failure_policy": "LOG_AND_CONTINUE",
                "formatter_config_json": {},
                "rate_limit_json": {},
                "status": "ENABLED",
            }
        ],
        "checkpoints": [],
    }

    class _Ok:
        ok = True
        conflicts: list = []
        warnings: list = []
        unsupported: list = []
        findings: list = []
        classification_summary = None
        dry_run = None

    monkeypatch.setattr(import_validator, "validate_import_bundle", lambda *a, **k: _Ok())
    monkeypatch.setattr(backup_service, "validate_import_bundle", lambda *a, **k: _Ok())
    token = backup_service.preview_token_for(bundle, "additive")
    body = ImportApplyRequest(
        bundle=bundle,
        mode="additive",
        confirm=True,
        preview_token=token,
    )
    with pytest.raises(Exception) as exc:
        backup_service.apply_import(db_session, body)
    detail = getattr(exc.value, "detail", None) or {}
    if isinstance(detail, dict):
        assert detail.get("error_code") == "IMPORT_ROUTE_DESTINATION_UNMAPPED"
    else:
        assert "IMPORT_ROUTE_DESTINATION_UNMAPPED" in str(exc.value)
    # Local destination must remain unbound by the foreign route.
    assert db_session.query(Route).filter(Route.destination_id == int(local.id)).count() == 0


def _seed_route_processing_state(db: Session, route_id: int) -> None:
    db.add_all(
        [
            RouteProtectionRule(
                route_id=route_id,
                field_path="$.user.email",
                sensitivity_class="pii",
                protection_mode="hash",
                enabled=True,
                created_by="seed",
            ),
            RouteClassificationRule(
                route_id=route_id,
                name="high-severity",
                enabled=True,
                condition_json={"field": "severity", "equals": "high"},
                classification_level="CONFIDENTIAL",
            ),
            RoutePolicyRule(
                route_id=route_id,
                name="drop-low",
                enabled=True,
                condition_json={"field": "severity", "equals": "low"},
                action_type="drop",
            ),
            RouteMapping(route_id=route_id, field_mappings_json={"a": "$.x"}, raw_payload_mode=None),
            RouteEnrichment(
                route_id=route_id,
                enrichment_json={"vendor": "acme"},
                override_policy="KEEP_EXISTING",
                enabled=True,
            ),
        ]
    )
    db.flush()


def test_clone_stream_copies_route_protection_and_processing_rules(client: TestClient, db_session: Session) -> None:
    """A cloned Stream keeps its Destinations, so it must keep the Route-level data protection too."""
    ids = _seed_connector_graph(db_session)
    orig = db_session.query(Route).filter(Route.stream_id == ids["stream_id"]).one()
    _seed_route_processing_state(db_session, int(orig.id))

    res = client.post(f"/api/v1/backup/streams/{ids['stream_id']}/clone", json={})
    assert res.status_code == 200
    new_sid = res.json()["stream_ids"][0]
    cloned = db_session.query(Route).filter(Route.stream_id == new_sid).one()
    assert int(cloned.id) != int(orig.id)

    prot = db_session.query(RouteProtectionRule).filter(RouteProtectionRule.route_id == cloned.id).all()
    assert [(r.field_path, r.sensitivity_class, r.protection_mode, r.enabled) for r in prot] == [
        ("$.user.email", "pii", "hash", True)
    ]
    assert prot[0].source_finding_id is None
    cls = db_session.query(RouteClassificationRule).filter(RouteClassificationRule.route_id == cloned.id).all()
    assert [(r.name, r.classification_level, r.condition_json) for r in cls] == [
        ("high-severity", "CONFIDENTIAL", {"field": "severity", "equals": "high"})
    ]
    pol = db_session.query(RoutePolicyRule).filter(RoutePolicyRule.route_id == cloned.id).all()
    assert [(r.name, r.action_type) for r in pol] == [("drop-low", "drop")]
    rm = db_session.query(RouteMapping).filter(RouteMapping.route_id == cloned.id).one()
    assert rm.field_mappings_json == {"a": "$.x"}
    re_ = db_session.query(RouteEnrichment).filter(RouteEnrichment.route_id == cloned.id).one()
    assert re_.enrichment_json == {"vendor": "acme"}

    # The source Stream keeps exactly its own rows (the clone must copy, not move or share).
    assert db_session.query(RouteProtectionRule).filter(RouteProtectionRule.route_id == orig.id).count() == 1
    assert db_session.query(RouteClassificationRule).filter(RouteClassificationRule.route_id == orig.id).count() == 1
    assert db_session.query(RoutePolicyRule).filter(RoutePolicyRule.route_id == orig.id).count() == 1


def test_clone_stream_without_route_state_still_clones(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    res = client.post(f"/api/v1/backup/streams/{ids['stream_id']}/clone", json={})
    assert res.status_code == 200
    new_sid = res.json()["stream_ids"][0]
    cloned = db_session.query(Route).filter(Route.stream_id == new_sid).one()
    assert db_session.query(RouteProtectionRule).filter(RouteProtectionRule.route_id == cloned.id).count() == 0


def test_clone_stream_remaps_governance_route_overrides_to_cloned_routes(
    client: TestClient, db_session: Session
) -> None:
    ids = _seed_connector_graph(db_session)
    orig_route = db_session.query(Route).filter(Route.stream_id == ids["stream_id"]).one()
    stream = db_session.get(Stream, ids["stream_id"])
    assert stream is not None
    stream.config_json = {
        **(stream.config_json or {}),
        "governance": {
            "enabled": True,
            "route_overrides": [
                {"override_key": "ovr-route", "route_id": int(orig_route.id), "protection_action": "hash"},
                {"override_key": "ovr-stream-wide", "route_id": None, "protection_action": "mask"},
                {"override_key": "ovr-foreign", "route_id": int(orig_route.id) + 100000, "protection_action": "hash"},
            ],
        },
    }
    db_session.flush()

    res = client.post(f"/api/v1/backup/streams/{ids['stream_id']}/clone", json={})
    assert res.status_code == 200
    new_sid = res.json()["stream_ids"][0]
    cloned_route = db_session.query(Route).filter(Route.stream_id == new_sid).one()
    cloned_stream = db_session.get(Stream, new_sid)
    assert cloned_stream is not None
    overrides = cloned_stream.config_json["governance"]["route_overrides"]
    by_key = {o["override_key"]: o for o in overrides}
    assert by_key["ovr-route"]["route_id"] == int(cloned_route.id)
    assert by_key["ovr-route"]["protection_action"] == "hash"
    assert by_key["ovr-stream-wide"]["route_id"] is None
    # An override that pointed at a Route outside the source Stream is dropped rather than copied.
    assert "ovr-foreign" not in by_key

    # The source Stream keeps pointing at its own Route.
    db_session.refresh(stream)
    src = {o["override_key"]: o for o in stream.config_json["governance"]["route_overrides"]}
    assert src["ovr-route"]["route_id"] == int(orig_route.id)
    assert "ovr-foreign" in src


# --- Connector clone / export / import carry Route children (same class as the Stream Clone fix) ---


def _assert_route_children_copied(db: Session, new_route_id: int) -> None:
    prot = db.query(RouteProtectionRule).filter(RouteProtectionRule.route_id == new_route_id).all()
    assert [(r.field_path, r.sensitivity_class, r.protection_mode, r.enabled) for r in prot] == [
        ("$.user.email", "pii", "hash", True)
    ]
    assert prot[0].source_finding_id is None
    cls = db.query(RouteClassificationRule).filter(RouteClassificationRule.route_id == new_route_id).all()
    assert [(r.name, r.classification_level, r.condition_json) for r in cls] == [
        ("high-severity", "CONFIDENTIAL", {"field": "severity", "equals": "high"})
    ]
    pol = db.query(RoutePolicyRule).filter(RoutePolicyRule.route_id == new_route_id).all()
    assert [(r.name, r.action_type, r.condition_json) for r in pol] == [
        ("drop-low", "drop", {"field": "severity", "equals": "low"})
    ]
    rm = db.query(RouteMapping).filter(RouteMapping.route_id == new_route_id).one()
    assert rm.field_mappings_json == {"a": "$.x"}
    re_ = db.query(RouteEnrichment).filter(RouteEnrichment.route_id == new_route_id).one()
    assert re_.enrichment_json == {"vendor": "acme"}
    assert re_.override_policy == "KEEP_EXISTING"


def _set_governance_overrides(db: Session, stream_id: int, route_id: int) -> None:
    stream = db.get(Stream, stream_id)
    assert stream is not None
    stream.config_json = {
        **(stream.config_json or {}),
        "governance": {
            "enabled": True,
            "route_overrides": [
                {"override_key": "ovr-route", "route_id": route_id, "protection_action": "hash"},
                {"override_key": "ovr-stream-wide", "route_id": None, "protection_action": "mask"},
                {"override_key": "ovr-foreign", "route_id": route_id + 100000, "protection_action": "hash"},
            ],
        },
    }
    db.commit()


def test_clone_connector_copies_route_children_and_remaps_overrides(client: TestClient, db_session: Session) -> None:
    """Old code: connector clone goes through export/import, which dropped every Route child row
    (RouteProtectionRule count on the cloned Route was 0) and kept governance route_overrides pointing at the
    source connector's Route id."""
    ids = _seed_connector_graph(db_session)
    orig_route = db_session.query(Route).filter(Route.stream_id == ids["stream_id"]).one()
    _seed_route_processing_state(db_session, int(orig_route.id))
    _set_governance_overrides(db_session, ids["stream_id"], int(orig_route.id))

    res = client.post(f"/api/v1/backup/connectors/{ids['connector_id']}/clone", json={"name_suffix": " (clone)"})
    assert res.status_code == 200, res.text
    new_cid = res.json()["connector_id"]
    new_stream = db_session.query(Stream).filter(Stream.connector_id == new_cid).one()
    cloned_route = db_session.query(Route).filter(Route.stream_id == new_stream.id).one()
    assert int(cloned_route.id) != int(orig_route.id)

    _assert_route_children_copied(db_session, int(cloned_route.id))

    by_key = {o["override_key"]: o for o in new_stream.config_json["governance"]["route_overrides"]}
    assert by_key["ovr-route"]["route_id"] == int(cloned_route.id)
    assert by_key["ovr-stream-wide"]["route_id"] is None
    assert "ovr-foreign" not in by_key

    # The source connector keeps exactly its own rows and overrides.
    assert db_session.query(RouteProtectionRule).filter(RouteProtectionRule.route_id == orig_route.id).count() == 1
    src_stream = db_session.get(Stream, ids["stream_id"])
    db_session.refresh(src_stream)
    src = {o["override_key"]: o for o in src_stream.config_json["governance"]["route_overrides"]}
    assert src["ovr-route"]["route_id"] == int(orig_route.id)


def test_stream_export_import_round_trip_carries_route_children(client: TestClient, db_session: Session) -> None:
    """Old code: the export had no Route child keys and additive import created a bare Route."""
    ids = _seed_connector_graph(db_session)
    orig_route = db_session.query(Route).filter(Route.stream_id == ids["stream_id"]).one()
    _seed_route_processing_state(db_session, int(orig_route.id))
    _set_governance_overrides(db_session, ids["stream_id"], int(orig_route.id))

    bundle = client.get(f"/api/v1/backup/streams/{ids['stream_id']}/export?include_destinations=true").json()
    exported_route = bundle["routes"][0]
    assert [p["field_path"] for p in exported_route["protection_rules"]] == ["$.user.email"]
    assert "source_finding_id" not in exported_route["protection_rules"][0]
    assert exported_route["route_mapping"]["field_mappings_json"] == {"a": "$.x"}
    assert bundle["export_integrity"]["secrets_masked"] is True

    prev = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
    assert prev["ok"] is True, prev
    applied = client.post(
        "/api/v1/backup/import/apply",
        json={
            "bundle": bundle,
            "mode": "additive",
            "confirm": True,
            "preview_token": prev["preview_token"],
            "on_name_conflict": "rename",
        },
    )
    assert applied.status_code == 200, applied.text
    new_sid = applied.json()["created"]["stream_ids"][0]
    new_route = db_session.query(Route).filter(Route.stream_id == new_sid).one()
    _assert_route_children_copied(db_session, int(new_route.id))
    new_stream = db_session.get(Stream, new_sid)
    by_key = {o["override_key"]: o for o in new_stream.config_json["governance"]["route_overrides"]}
    assert by_key["ovr-route"]["route_id"] == int(new_route.id)
    assert "ovr-foreign" not in by_key


def test_export_masks_route_enrichment_secret_and_import_does_not_persist_placeholder(
    client: TestClient, db_session: Session
) -> None:
    """Route enrichment static values with secret-shaped keys must not leave the API raw."""
    ids = _seed_connector_graph(db_session)
    orig_route = db_session.query(Route).filter(Route.stream_id == ids["stream_id"]).one()
    db_session.add(
        RouteEnrichment(
            route_id=int(orig_route.id),
            enrichment_json={"vendor": "acme", "api_key": "route-enrichment-secret-xyz"},
            override_policy="KEEP_EXISTING",
            enabled=True,
        )
    )
    db_session.commit()

    res = client.get(f"/api/v1/backup/connectors/{ids['connector_id']}/export?include_destinations=true")
    assert "route-enrichment-secret-xyz" not in res.text
    bundle = res.json()
    assert bundle["routes"][0]["route_enrichment"]["enrichment_json"] == {"vendor": "acme", "api_key": "********"}
    assert bundle["export_integrity"]["secrets_masked"] is True

    res = client.post(f"/api/v1/backup/connectors/{ids['connector_id']}/clone", json={})
    assert res.status_code == 200, res.text
    new_stream = db_session.query(Stream).filter(Stream.connector_id == res.json()["connector_id"]).one()
    cloned_route = db_session.query(Route).filter(Route.stream_id == new_stream.id).one()
    re_ = db_session.query(RouteEnrichment).filter(RouteEnrichment.route_id == cloned_route.id).one()
    assert re_.enrichment_json == {"vendor": "acme"}


def test_export_route_without_children_has_no_child_keys(client: TestClient, db_session: Session) -> None:
    """Routes without children export exactly as before (no new keys)."""
    ids = _seed_connector_graph(db_session)
    bundle = client.get(f"/api/v1/backup/connectors/{ids['connector_id']}/export").json()
    route = bundle["routes"][0]
    for key in ("protection_rules", "classification_rules", "policy_rules", "route_mapping", "route_enrichment"):
        assert key not in route


def test_legacy_bundle_without_route_children_still_imports(client: TestClient, db_session: Session) -> None:
    """Backward compatibility: bundles exported before Route children existed import unchanged."""
    ids = _seed_connector_graph(db_session)
    bundle = client.get(f"/api/v1/backup/connectors/{ids['connector_id']}/export?include_destinations=true").json()
    for r in bundle["routes"]:
        for key in ("protection_rules", "classification_rules", "policy_rules", "route_mapping", "route_enrichment"):
            r.pop(key, None)
    prev = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
    assert prev["ok"] is True, prev
    applied = client.post(
        "/api/v1/backup/import/apply",
        json={
            "bundle": bundle,
            "mode": "additive",
            "confirm": True,
            "preview_token": prev["preview_token"],
            "on_name_conflict": "rename",
        },
    )
    assert applied.status_code == 200, applied.text
    new_sid = applied.json()["created"]["stream_ids"][0]
    new_route = db_session.query(Route).filter(Route.stream_id == new_sid).one()
    assert db_session.query(RouteProtectionRule).filter(RouteProtectionRule.route_id == new_route.id).count() == 0
    assert db_session.query(RouteMapping).filter(RouteMapping.route_id == new_route.id).count() == 0


def test_import_preview_blocks_malformed_route_children(client: TestClient, db_session: Session) -> None:
    """Old code ignored the keys entirely; a malformed child row must block preview instead of failing apply."""
    ids = _seed_connector_graph(db_session)
    bundle = client.get(f"/api/v1/backup/connectors/{ids['connector_id']}/export?include_destinations=true").json()
    bundle["routes"][0]["protection_rules"] = [
        {"field_path": "$.a", "sensitivity_class": "pii", "protection_mode": "hash"},
        {"field_path": "$.a", "sensitivity_class": "pii", "protection_mode": "hash"},
        {"field_path": "$.b"},
    ]
    bundle["routes"][0]["route_mapping"] = ["not-an-object"]
    prev = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
    assert prev["ok"] is False
    codes = [c["code"] for c in prev["conflicts"]]
    assert codes.count("INVALID_ROUTE_CHILD_ROW") == 3

@pytest.mark.parametrize("path", ["stream_clone", "connector_clone", "export_import"])
def test_stream_governance_rules_survive_configuration_transfer(
    client: TestClient, db_session: Session, path: str
) -> None:
    ids = _seed_connector_graph(db_session)
    sid = ids["stream_id"]
    original = db_session.get(Stream, sid)
    route = db_session.query(Route).filter(Route.stream_id == sid).one()
    _set_governance_overrides(db_session, sid, int(route.id))
    cfg = original.config_json
    original.config_json = {**cfg, "governance": {**cfg["governance"], "rules": [
        {"field_path": "$.user.email", "route_overrides": [
            {"route_id": int(route.id), "protection_action": "hash"},
            {"route_id": int(route.id) + 100000, "protection_action": "mask"},
        ]}
    ]}}
    db_session.add_all([
        StreamProtectionRule(stream_id=sid, field_path="$.user.email",
                             sensitivity_class="pii", protection_mode="hash",
                             enabled=True, created_by="backup-test"),
        StreamClassificationRule(stream_id=sid, name="classify", enabled=False,
                                 condition_json={"sensitivity_class": "pii"},
                                 classification_level="CONFIDENTIAL"),
        StreamPolicyRule(stream_id=sid, name="policy", enabled=True,
                         condition_json={"classification_level": "CONFIDENTIAL"},
                         action_type="audit_only"),
    ])
    db_session.commit()
    if path == "stream_clone":
        response = client.post(f"/api/v1/backup/streams/{sid}/clone", json={})
        assert response.status_code == 200, response.text
        new_sid = response.json()["stream_ids"][0]
    elif path == "connector_clone":
        response = client.post(f"/api/v1/backup/connectors/{ids['connector_id']}/clone", json={})
        assert response.status_code == 200, response.text
        new_sid = response.json()["stream_ids"][0]
    else:
        bundle = client.get(f"/api/v1/backup/streams/{sid}/export?include_destinations=true&include_checkpoints=false").json()
        assert bundle["export_integrity"]["secrets_masked"] is True
        assert bundle["streams"][0]["protection_rules"][0]["field_path"] == "$.user.email"
        assert "source_finding_id" not in bundle["streams"][0]["protection_rules"][0]
        prev = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
        assert prev["ok"] is True, prev
        response = client.post("/api/v1/backup/import/apply", json={
            "bundle": bundle, "mode": "additive", "confirm": True,
            "preview_token": prev["preview_token"], "on_name_conflict": "rename",
        })
        assert response.status_code == 200, response.text
        new_sid = response.json()["created"]["stream_ids"][0]
    clone = db_session.get(Stream, new_sid)
    assert clone.enabled is False and clone.status == "STOPPED"
    new_route = db_session.query(Route).filter(Route.stream_id == new_sid).one()
    for model, fields in (
        (StreamProtectionRule, ("field_path", "sensitivity_class", "protection_mode", "enabled", "created_by")),
        (StreamClassificationRule, ("name", "enabled", "condition_json", "classification_level")),
        (StreamPolicyRule, ("name", "enabled", "condition_json", "action_type")),
    ):
        source = db_session.query(model).filter(model.stream_id == sid).one()
        copied = db_session.query(model).filter(model.stream_id == new_sid).one()
        assert copied.id != source.id
        assert [getattr(copied, f) for f in fields] == [getattr(source, f) for f in fields]
        if model is StreamProtectionRule:
            assert copied.source_finding_id is None
    nested = clone.config_json["governance"]["rules"][0]["route_overrides"]
    assert [x["route_id"] for x in nested] == [int(new_route.id)]
    db_session.refresh(original)
    assert original.config_json["governance"]["rules"][0]["route_overrides"][0]["route_id"] == int(route.id)
    assert db_session.query(Checkpoint).filter(Checkpoint.stream_id == new_sid).count() == 0


def test_import_preview_rejects_invalid_stream_governance_rows(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    bundle = client.get(f"/api/v1/backup/streams/{ids['stream_id']}/export?include_destinations=true").json()
    bundle["streams"][0]["protection_rules"] = [
        {"field_path": "$.x", "sensitivity_class": "pii", "protection_mode": "hash"},
        {"field_path": "$.x", "sensitivity_class": "pii", "protection_mode": "hash"},
    ]
    bundle["streams"][0]["policy_rules"] = [
        {"name": "bad condition", "action_type": "audit_only", "condition_json": []}
    ]
    preview = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
    assert preview["ok"] is False
    assert sum(c["code"] == "INVALID_STREAM_CHILD_ROW" for c in preview["conflicts"]) >= 2


def test_import_preview_blocks_unknown_governance_modes_and_missing_conditions(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    bundle = client.get(f"/api/v1/backup/streams/{ids['stream_id']}/export?include_destinations=true").json()
    stream = bundle["streams"][0]
    stream["protection_rules"] = [
        {"field_path": "$.x", "sensitivity_class": "pii", "protection_mode": "not_a_mode"},
    ]
    stream["classification_rules"] = [
        {"name": "bad", "classification_level": "CONFIDENTIAL", "condition_json": {}},
    ]
    stream["policy_rules"] = [
        {"name": "bad", "action_type": "not_an_action", "condition_json": {"sensitivity_class": "pii"}},
    ]
    preview = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
    assert preview["ok"] is False
    assert sum(c["code"] == "INVALID_STREAM_CHILD_ROW" for c in preview["conflicts"]) == 3


def test_export_masks_stream_rule_values_and_preview_rejects_redacted_rule(client: TestClient, db_session: Session) -> None:
    ids = _seed_connector_graph(db_session)
    # A synthetic legacy condition with an extra secret-shaped key; it must not leak or be silently altered.
    db_session.add(StreamPolicyRule(
        stream_id=ids["stream_id"], name="rule", enabled=True, action_type="audit_only",
        condition_json={"sensitivity_class": "pii", "api_key": "fixture-rule-secret-123"},
    ))
    db_session.commit()
    response = client.get(f"/api/v1/backup/streams/{ids['stream_id']}/export?include_destinations=true")
    assert response.status_code == 200, response.text
    assert "fixture-rule-secret-123" not in response.text
    bundle = response.json()
    assert bundle["streams"][0]["policy_rules"][0]["condition_json"]["api_key"] == "********"
    assert bundle["export_integrity"]["secrets_masked"] is True
    preview = client.post("/api/v1/backup/import/preview", json={"bundle": bundle, "mode": "additive"}).json()
    assert preview["ok"] is False
    assert any(c["code"] == "INVALID_STREAM_CHILD_ROW" for c in preview["conflicts"])
    assert "fixture-rule-secret-123" not in str(preview)
