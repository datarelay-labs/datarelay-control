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


@pytest.mark.parametrize("operation", ["auth", "api"])
def test_bound_preview_uses_exact_saved_snapshot(isolated_db, monkeypatch, operation):
    import httpx
    from app.runtime.preview_service import run_connector_auth_test, run_http_api_test

    isolated_db.execute(S.update().where(S.c.id == 11).values(
        auth_json={"auth_type": "bearer", "bearer_token": "fixture-secret"}))
    isolated_db.commit()
    reference = read_saved_http_reference(isolated_db, 1)
    draft = HttpDiscoveryDraft(reference=reference, endpoint="/v1/events")
    auth_request, api_request = prepare_discovery_requests(isolated_db, draft)
    requests = []

    class FixtureClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def request(self, method, url, **kwargs):
            requests.append((method, url, kwargs.get("headers") or {}))
            return httpx.Response(200, request=httpx.Request(method, url),
                                  json={"data": {"events": [{"id": "fixture-1"}]}})

    # Real product preview/auth logic, simulated transport only.
    monkeypatch.setattr("app.runtime.preview_service.httpx.Client",
                        lambda *args, **kwargs: FixtureClient())
    if operation == "auth":
        result = run_connector_auth_test(auth_request, isolated_db,
                                         expected_source_reference=reference)
    else:
        result = run_http_api_test(api_request, isolated_db,
                                   expected_source_reference=reference)
        assert any(x.path == "$.data.events" for x in result.analysis.detected_arrays)
    assert result.ok
    assert len(requests) == 1
    method, url, headers = requests[0]
    assert (method, url) == ("GET", "https://fixture.invalid/v1/events")
    assert httpx.Headers(headers)["Authorization"] == "Bearer fixture-secret"
    assert "fixture-secret" not in result.model_dump_json()


@pytest.mark.parametrize("operation", ["auth", "api"])
@pytest.mark.parametrize("change", ["connector", "source", "ambiguity", "different_connector",
                                    "inline_override", "no_database"])
def test_bound_preview_rejects_before_transport(isolated_db, operation, change):
    from app.runtime.preview_service import PreviewRequestError, run_connector_auth_test, run_http_api_test

    reference = read_saved_http_reference(isolated_db, 1)
    draft = HttpDiscoveryDraft(reference=reference, endpoint="/events")
    auth_request, api_request = prepare_discovery_requests(isolated_db, draft)
    db = isolated_db
    if change == "connector":
        db.execute(C.update().where(C.c.id == 1).values(updated_at=NOW + timedelta(seconds=1)))
    elif change == "source":
        db.execute(S.update().where(S.c.id == 11).values(updated_at=NOW + timedelta(seconds=1)))
    elif change == "ambiguity":
        db.execute(S.insert().values(id=12, connector_id=1, source_type="HTTP_API_POLLING",
                   config_json={}, auth_json={}, created_at=NOW, updated_at=NOW, enabled=True))
    elif change == "different_connector":
        auth_request = auth_request.model_copy(update={"connector_id": 2})
        api_request = api_request.model_copy(update={"connector_id": 2})
    elif change == "inline_override":
        auth_request = auth_request.model_copy(update={"inline_flat_source": {"base_url": "https://fixture.invalid"}})
        api_request = api_request.model_copy(update={"source_config": {"base_url": "https://fixture.invalid"}})
    elif change == "no_database":
        db = None
    isolated_db.commit()
    with patch("app.runtime.preview_service.httpx.Client") as transport, \
         patch("app.runtime.preview_service._load_source_config_for_connector") as legacy:
        with pytest.raises(PreviewRequestError) as exc:
            if operation == "auth":
                run_connector_auth_test(auth_request, db, expected_source_reference=reference)
            else:
                run_http_api_test(api_request, db, expected_source_reference=reference)
        assert exc.value.status_code == 409
        assert exc.value.detail == {"error_code": "CONNECTOR_REFERENCE_UNAVAILABLE_OR_STALE"}
        transport.assert_not_called()
        legacy.assert_not_called()


@pytest.mark.parametrize("patch_fields", [
    {"method": "POST"}, {"test_path": "//fixture.invalid"}, {"test_path": "/../a"},
    {"test_url": "https://fixture.invalid"}, {"extra_headers": {"x": "y"}},
    {"query_params": {"q": "x"}}, {"json_body": {}}, {"remote_file_stream_config": {}},
])
def test_bound_auth_service_rejects_unapproved_request_shapes(isolated_db, patch_fields):
    from app.runtime.preview_service import PreviewRequestError, run_connector_auth_test

    reference = read_saved_http_reference(isolated_db, 1)
    request, _ = prepare_discovery_requests(
        isolated_db, HttpDiscoveryDraft(reference=reference, endpoint="/events"))
    with patch("app.runtime.preview_service.httpx.Client") as transport:
        with pytest.raises(PreviewRequestError) as exc:
            run_connector_auth_test(request.model_copy(update=patch_fields), isolated_db,
                                    expected_source_reference=reference)
        assert exc.value.status_code == 409
        transport.assert_not_called()


@pytest.mark.parametrize("patch_fields", [
    {"stream_config": {"method": "POST", "endpoint": "/events"}},
    {"stream_config": {"method": "GET", "endpoint": "//fixture.invalid"}},
    {"stream_config": {"method": "GET", "endpoint": "/../a"}},
    {"stream_config": {"method": "GET", "endpoint": "/events", "query_params": {}}},
    {"checkpoint": {}}, {"fetch_sample": False},
])
def test_bound_api_service_rejects_unapproved_request_shapes(isolated_db, patch_fields):
    from app.runtime.preview_service import PreviewRequestError, run_http_api_test

    reference = read_saved_http_reference(isolated_db, 1)
    _, request = prepare_discovery_requests(
        isolated_db, HttpDiscoveryDraft(reference=reference, endpoint="/events"))
    with patch("app.runtime.preview_service.httpx.Client") as transport:
        with pytest.raises(PreviewRequestError) as exc:
            run_http_api_test(request.model_copy(update=patch_fields), isolated_db,
                              expected_source_reference=reference)
        assert exc.value.status_code == 409
        transport.assert_not_called()


@pytest.mark.parametrize("bounded", [False, True])
def test_real_loopback_saved_connector_discovery(isolated_db, monkeypatch, bounded):
    """Real local HTTP fixture only; no external target or production data."""
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from app.native_mcp.discovery_analysis import RecordSelection, analyze_selection, discover_candidates
    from app.runtime.preview_service import run_connector_auth_test, run_http_api_test

    requests = []
    payload = {"next_cursor": "fixture-cursor", "data": {"events": [
        {"event": {"id": str(i), "timestamp": "2026-12-15T00:00:00Z",
                   **({"rare": True} if i == 0 else {})}}
        for i in range(20)]}}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization")))
            if self.path != "/v1/events" or self.headers.get("Authorization") != "Bearer fixture-only":
                self.send_error(401)
                return
            data = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        try:
            isolated_db.execute(S.update().where(S.c.id == 11).values(
                config_json={"base_url": f"http://127.0.0.1:{server.server_port}", "verify_ssl": True},
                auth_json={"auth_type": "bearer", "bearer_token": "fixture-only"}))
            isolated_db.commit()
            reference = read_saved_http_reference(isolated_db, 1)
            draft = HttpDiscoveryDraft(reference=reference, endpoint="/v1/events")
            auth_request, api_request = prepare_discovery_requests(isolated_db, draft)
            if bounded:
                from app.http.bounded_probe import ApprovedProbeRoute
                route = ApprovedProbeRoute(f"http://127.0.0.1:{server.server_port}/v1/events", "127.0.0.1")
                from app.native_mcp.discovery_session import fetch_bound_sample
                bound_sample = fetch_bound_sample(isolated_db, draft, route)
                candidates = bound_sample.candidates(isolated_db)
                result = bound_sample.select(isolated_db, RecordSelection(
                    event_array_path="$.data.events", event_root_path="$.event"))
            else:
                auth = run_connector_auth_test(auth_request, isolated_db, expected_source_reference=reference)
                assert auth.ok
                preview = run_http_api_test(api_request, isolated_db, expected_source_reference=reference)
                candidates = discover_candidates(preview)
                result = analyze_selection(preview, RecordSelection(
                    event_array_path="$.data.events", event_root_path="$.event"))
            assert candidates.record_paths[0].path == "$.data.events"
            assert result.total_events == 20
            assert result.field_counts_complete
            assert next(f for f in result.fields if f.field_path == "$.rare").occurrence_count == 1
            assert not result.checkpoint_advanced and not result.delivery_performed and not result.persisted
            assert "fixture-only" not in result.model_dump_json()
            assert "fixture-cursor" not in candidates.model_dump_json()
            assert requests == [("/v1/events", "Bearer fixture-only")] * (1 if bounded else 2)
            require_current_http_reference(isolated_db, reference)
        finally:
            server.shutdown()
            worker.join(timeout=2)
            assert not worker.is_alive()


@pytest.fixture
def bound_checkpoint_fixture(isolated_db, monkeypatch):
    from app.http.bounded_probe import ApprovedProbeRoute
    from app.native_mcp.discovery_session import fetch_bound_sample
    from tests.test_native_mcp_discovery_analysis import response

    reference = read_saved_http_reference(isolated_db, 1)
    draft = HttpDiscoveryDraft(reference=reference, endpoint="/events")
    route = ApprovedProbeRoute("https://fixture.invalid/events", "127.0.0.1")
    payload = {"next_cursor": "fixture-envelope-cursor", "items": [
        {"id": i + 1, "timestamp": f"2026-12-15T00:00:{i:02d}Z"}
        for i in range(10)]}
    calls = []

    def preview(request, db, **kwargs):
        calls.append((request, db, kwargs))
        assert db is isolated_db
        assert kwargs["expected_source_reference"] == reference
        assert kwargs["approved_probe_route"] is route
        return response(payload)

    monkeypatch.setattr("app.native_mcp.discovery_session.run_http_api_test", preview)
    return fetch_bound_sample(isolated_db, draft, route), calls


@pytest.mark.parametrize("strategy,path,template", [
    ("cursor", "$.id", "{{checkpoint.next_cursor}}"),
    ("timestamp_watermark", "$.timestamp", "{{checkpoint.last_timestamp_ms}}"),
])
def test_confirm_checkpoint_in_same_bound_sample(isolated_db, bound_checkpoint_fixture, strategy, path, template):
    from app.native_mcp.discovery_analysis import RecordSelection
    from app.native_mcp.discovery_session import EventCheckpointChoice, confirm_event_checkpoint

    sample, calls = bound_checkpoint_fixture
    selection = RecordSelection(event_array_path="$.items", event_root_path="$")
    plan = confirm_event_checkpoint(isolated_db, sample, selection,
        EventCheckpointChoice(field_path=path, strategy=strategy,
            request_parameter="since", vendor_ordering_confirmed=True))
    assert plan.field_path == path and plan.template == template and plan.sample_records == 10
    assert plan.sample_validated and not plan.vendor_request_tested and not plan.executable
    assert not plan.persisted and not plan.checkpoint_advanced
    assert "fixture-envelope-cursor" not in plan.model_dump_json()
    assert len(calls) == 1


def test_bound_sample_rejects_stale_revision(isolated_db, bound_checkpoint_fixture):
    from app.native_mcp.discovery_session import DiscoverySessionRejected
    sample, calls = bound_checkpoint_fixture
    isolated_db.execute(S.update().where(S.c.id == 11).values(updated_at=NOW + timedelta(seconds=1)))
    isolated_db.commit()
    with pytest.raises(DiscoverySessionRejected):
        sample.candidates(isolated_db)
    assert len(calls) == 1


def test_bound_sample_rejects_expired_context(isolated_db, bound_checkpoint_fixture, monkeypatch):
    from app.native_mcp.discovery_session import DiscoverySessionRejected

    sample, calls = bound_checkpoint_fixture
    monkeypatch.setattr("app.native_mcp.discovery_session.time.monotonic", lambda: sample._expires_at)
    with pytest.raises(DiscoverySessionRejected):
        sample.candidates(isolated_db)
    assert len(calls) == 1


def test_envelope_cursor_not_mapped_to_event_checkpoint(isolated_db, bound_checkpoint_fixture):
    from app.native_mcp.discovery_analysis import RecordSelection
    from app.native_mcp.discovery_session import (
        DiscoverySessionRejected, EventCheckpointChoice, confirm_event_checkpoint,
    )
    sample, calls = bound_checkpoint_fixture
    with pytest.raises(DiscoverySessionRejected):
        confirm_event_checkpoint(isolated_db, sample,
            RecordSelection(event_array_path="$.items", event_root_path="$"),
            EventCheckpointChoice(field_path="$.next_cursor", strategy="cursor",
                request_parameter="cursor", vendor_ordering_confirmed=True))
    assert len(calls) == 1


@pytest.mark.parametrize("change", [
    {"id":"opaque-id"}, {"id":True}, {"id":1}, {"id":-1},
])
def test_cursor_choice_rejects_unordered_or_duplicate_values(isolated_db, bound_checkpoint_fixture, change):
    from app.native_mcp.discovery_analysis import RecordSelection
    from app.native_mcp.discovery_session import (
        BoundDiscoverySample, DiscoverySessionRejected, EventCheckpointChoice, confirm_event_checkpoint,
    )
    sample, calls = bound_checkpoint_fixture
    modified = sample._result.model_copy(deep=True)
    modified.response.parsed_json["items"][1].update(change)
    sample = BoundDiscoverySample(sample._draft, modified, sample._expires_at)
    with pytest.raises(DiscoverySessionRejected):
        confirm_event_checkpoint(isolated_db, sample, RecordSelection(
            event_array_path="$.items", event_root_path="$"),
            EventCheckpointChoice(field_path="$.id", strategy="cursor",
                request_parameter="cursor", vendor_ordering_confirmed=True))
    assert len(calls) == 1


def test_timestamp_choice_rejects_mixed_zone_and_duplicate_values(isolated_db, bound_checkpoint_fixture):
    from app.native_mcp.discovery_analysis import RecordSelection
    from app.native_mcp.discovery_session import (
        BoundDiscoverySample, DiscoverySessionRejected, EventCheckpointChoice, confirm_event_checkpoint,
    )
    sample, calls = bound_checkpoint_fixture
    for value in ("2026-12-15T01:00:01+01:00", "2026-12-15T00:00:00Z", "invalid"):
        modified = sample._result.model_copy(deep=True)
        modified.response.parsed_json["items"][1]["timestamp"] = value
        candidate = BoundDiscoverySample(sample._draft, modified, sample._expires_at)
        with pytest.raises(DiscoverySessionRejected):
            confirm_event_checkpoint(isolated_db, candidate, RecordSelection(
                event_array_path="$.items", event_root_path="$"),
                EventCheckpointChoice(field_path="$.timestamp", strategy="timestamp_watermark",
                    request_parameter="since", vendor_ordering_confirmed=True))
    assert len(calls) == 1


def test_fetch_discards_result_when_source_changed_during_io(isolated_db, monkeypatch):
    from app.http.bounded_probe import ApprovedProbeRoute
    from app.native_mcp.discovery_session import fetch_bound_sample, DiscoverySessionRejected
    from tests.test_native_mcp_discovery_analysis import response
    reference = read_saved_http_reference(isolated_db, 1)
    draft = HttpDiscoveryDraft(reference=reference, endpoint="/events")

    def preview(*args, **kwargs):
        isolated_db.execute(S.update().where(S.c.id == 11).values(updated_at=NOW + timedelta(seconds=1)))
        isolated_db.commit()
        return response({"items":[{"id":1}]})

    monkeypatch.setattr("app.native_mcp.discovery_session.run_http_api_test", preview)
    with pytest.raises(DiscoverySessionRejected):
        fetch_bound_sample(isolated_db, draft, ApprovedProbeRoute("https://fixture.invalid/events","127.0.0.1"))
