"""Real isolated SQL metadata binding and non-executing request contract."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.connectors.models import Connector
from app.sources.models import Source
from app.native_mcp.connector_reference import (
    ConnectorReferenceRejected, HttpDiscoveryDraft, SavedHttpConnectorReference,
    prepare_discovery_requests, read_saved_http_reference, require_current_http_reference,
)

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)
C, S = Connector.__table__, Source.__table__


@pytest.fixture
def isolated_db():
    engine = create_engine("sqlite://")
    C.create(engine)
    S.create(engine)
    with Session(engine) as db:
        for cid in (1, 2, 3, 4, 5):
            db.execute(C.insert().values(id=cid, name="fixture", status="STOPPED",
                                         created_at=NOW, updated_at=NOW))
        for sid, cid, kind in [(11, 1, "HTTP_API_POLLING"), (21, 2, "HTTP_API_POLLING"),
                               (31, 3, "DATABASE_QUERY"), (41, 4, "DATABASE_QUERY"),
                               (42, 4, "HTTP_API_POLLING")]:
            db.execute(S.insert().values(id=sid, connector_id=cid, source_type=kind,
                        config_json={"base_url": "https://fixture.invalid"},
                        auth_json={"auth_type": "bearer", "token": "fixture-secret"},
                        created_at=NOW, updated_at=NOW, enabled=True))
        db.commit()
        yield db
    engine.dispose()


def test_positive_projection_does_not_select_config(isolated_db):
    statements = []
    event.listen(isolated_db.bind, "before_cursor_execute",
                 lambda conn, cursor, statement, params, context, many: statements.append(statement))
    reference = read_saved_http_reference(isolated_db, 1)
    assert reference.source_id == 11
    assert reference.connector_updated_at == reference.source_updated_at == NOW
    assert len(statements) == 1
    assert all(key not in statements[0] for key in ("auth_json", "config_json", "name"))
    assert "fixture" not in reference.model_dump_json()
    assert SavedHttpConnectorReference.model_validate_json(reference.model_dump_json()) == reference


@pytest.mark.parametrize("cid", [0, -1, True, "1", 3, 4, 5, 999])
def test_missing_ambiguous_unsupported_or_invalid(isolated_db, cid):
    with pytest.raises(ConnectorReferenceRejected, match="UNAVAILABLE_OR_STALE"):
        read_saved_http_reference(isolated_db, cid)


@pytest.mark.parametrize("field, value", [("connector_id", 2), ("source_id", 21),
                                            ("source_updated_at", NOW + timedelta(seconds=1)),
                                            ("connector_updated_at", NOW + timedelta(seconds=1))])
def test_mismatched_reference(isolated_db, field, value):
    reference = read_saved_http_reference(isolated_db, 1)
    with pytest.raises(ConnectorReferenceRejected):
        require_current_http_reference(isolated_db, reference.model_copy(update={field: value}))


@pytest.mark.parametrize("table, row_id", [(C, 1), (S, 11)])
def test_actual_revision_change_invalidates_reference(isolated_db, table, row_id):
    reference = read_saved_http_reference(isolated_db, 1)
    isolated_db.execute(table.update().where(table.c.id == row_id)
                        .values(updated_at=NOW + timedelta(seconds=1)))
    isolated_db.commit()
    with pytest.raises(ConnectorReferenceRejected):
        require_current_http_reference(isolated_db, reference)


def test_new_source_makes_previously_valid_reference_ambiguous(isolated_db):
    reference = read_saved_http_reference(isolated_db, 1)
    isolated_db.execute(S.insert().values(id=12, connector_id=1, source_type="HTTP_API_POLLING",
                        config_json={}, auth_json={}, created_at=NOW, updated_at=NOW, enabled=True))
    isolated_db.commit()
    with pytest.raises(ConnectorReferenceRejected):
        require_current_http_reference(isolated_db, reference)


@pytest.mark.parametrize("endpoint", ["https://fixture.invalid", "//fixture.invalid", "/../a",
                                      "/a/./b", "/a%2fb", "/a?x=y", "/a#b", "/a\\b",
                                      "/a b", "/a//b", "a", "/" + "x" * 512])
def test_endpoint_grammar_rejects_overrides(isolated_db, endpoint):
    with pytest.raises(ValidationError):
        HttpDiscoveryDraft(reference=read_saved_http_reference(isolated_db, 1), endpoint=endpoint)


@pytest.mark.parametrize("extra", [{"method": "POST"}, {"extra_headers": {}},
                                    {"source_config": {}}, {"test_url": "https://fixture.invalid"},
                                    {"checkpoint": {}}, {"query_params": {}}])
def test_reject_unapproved_parameters(isolated_db, extra):
    with pytest.raises(ValidationError):
        HttpDiscoveryDraft.model_validate({"reference": read_saved_http_reference(isolated_db, 1),
                                           "endpoint": "/events", **extra})


def test_existing_request_schemas_no_execution_or_secret_copy(isolated_db):
    draft = HttpDiscoveryDraft(reference=read_saved_http_reference(isolated_db, 1), endpoint="/v1/events")
    with patch("app.runtime.preview_service.run_http_api_test") as api, \
         patch("app.runtime.preview_service.run_connector_auth_test") as auth:
        auth_request, api_request = prepare_discovery_requests(isolated_db, draft)
        api.assert_not_called()
        auth.assert_not_called()
    assert auth_request.connector_id == api_request.connector_id == 1
    assert auth_request.inline_flat_source is None and auth_request.test_url is None
    assert not auth_request.extra_headers and not auth_request.query_params
    assert auth_request.test_path == "/v1/events"
    assert api_request.stream_config == {"method": "GET", "endpoint": "/v1/events"}
    assert not api_request.source_config and api_request.checkpoint is None
    assert "fixture-secret" not in api_request.model_dump_json() + auth_request.model_dump_json()
