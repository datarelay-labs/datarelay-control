"""Real SDK configuration journey; isolated fixture authority, no public grant changes."""
import asyncio
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import anyio
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request
from starlette.responses import Response

from tests.conftest import db_session, reset_db, db_engine, test_db_url, project_root, _guard_destructive_db_ops
from tests.test_platform_user_totp_mfa import PASSWORD
from app.auth.security import get_password_hash
from app.auth.role_guard import role_guard_middleware
from app.auth.login_throttle import reset_login_throttle_for_tests
from app.config import settings
from app.connectors.schemas import ConnectorCreate
from app.connectors.source_reference import read_saved_http_reference
from app.http.bounded_probe import ApprovedProbeRoute
from app.main import app
from app.native_mcp.configuration_tools import register_configuration_tools, register_processing_tools, RoutePreviewSummary
from app.native_mcp import transform_plan as tp, governance_plan as gp
from app.native_mcp.pipeline_preview import SavedRoutePreviewReference, preview_saved_route
from app.native_mcp.discovery_analysis import _bounded_payload
from pydantic import TypeAdapter
from app.native_mcp.connector_plan import validate_http_connector_draft
from app.native_mcp.discovery_session import fetch_bound_sample
from app.native_mcp.topology_transaction import review_disabled_topology, apply_reviewed_disabled_topology
from app.native_mcp.topology_plan import TopologyDraft, TopologyRejected
from app.platform_admin.models import PlatformUser
from app.streams.models import Stream
from app.routes.models import Route
from app.destinations.models import Destination
from app.checkpoints.models import Checkpoint
from app.audit.models import AuditLog


def test_sdk_operator_creates_and_discovers_disabled_topology(db_session, db_engine, test_db_url, monkeypatch):
    _guard_destructive_db_ops(test_db_url)
    monkeypatch.setattr(settings, "REQUIRE_AUTH", True)
    monkeypatch.setattr(settings, "AUTH_DEV_HEADER_TRUST", False)
    for feature in ("GDC_PROTECTION_ENABLED", "GDC_CLASSIFICATION_ENABLED", "GDC_SENSITIVE_DETECTION_ENABLED"):
        monkeypatch.setattr(settings, feature, True)
    reset_login_throttle_for_tests()
    db_session.add(PlatformUser(username="configuration-wire-operator", password_hash=get_password_hash(PASSWORD),
                               role="OPERATOR", status="ACTIVE", token_version=1))
    db_session.commit()
    factory = sessionmaker(bind=db_engine, autoflush=False)
    paths = []

    class SourceFixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            paths.append(self.path)
            body = json.dumps({"items": [{"id": n, "message": "fixture", "email": "sample@example.invalid"} for n in range(12)]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    source_server = ThreadingHTTPServer(("127.0.0.1", 0), SourceFixture)
    source_thread = threading.Thread(target=source_server.serve_forever, daemon=True)
    source_thread.start()
    base = f"http://127.0.0.1:{source_server.server_port}"
    prefix = settings.API_PREFIX.rstrip("/")
    sample = None
    created_reference = None
    topology = None
    transformed = None
    governed = None
    previews = {}
    with TestClient(app) as client:
        login = client.post(prefix + "/auth/login", json={"username": "configuration-wire-operator", "password": PASSWORD})
        assert login.status_code == 200
        headers = {"Authorization": "Bearer " + login.json()["access_token"]}

        async def authorized(path, method="POST"):
            # Real existing middleware resolves signed JWT and current role.
            # Test-only adapter; never installed on the MCP read grant.
            request = Request({"type": "http", "scheme": "http", "path": prefix + path,
                               "method": method, "headers": [(b"authorization", headers["Authorization"].encode())]})
            async def accepted(_request):
                return Response(status_code=204)
            result = await role_guard_middleware(request, accepted)
            if result.status_code != 204:
                raise TopologyRejected("PRODUCT_AUTHORITY_REQUIRED")
            return request

        async def create(draft):
            nonlocal created_reference
            if created_reference is not None:
                raise TopologyRejected()
            if draft.name != "wire source" or draft.base_url != base or not validate_http_connector_draft(draft.model_dump()).valid:
                raise TopologyRejected()
            def execute():
                payload = ConnectorCreate(**draft.model_dump(), status="STOPPED", verify_ssl=True,
                                          auth_health_check_interval="disabled")
                response = client.post(prefix + "/connectors/", headers=headers, json=payload.model_dump(mode="json"))
                if response.status_code != 201:
                    raise TopologyRejected()
                with factory() as db:
                    return read_saved_http_reference(db, response.json()["id"])
            created_reference = await anyio.to_thread.run_sync(execute)
            return created_reference

        async def discover(draft):
            nonlocal sample
            if draft.reference != created_reference or draft.endpoint != "/events":
                raise TopologyRejected()
            await authorized(f"/connectors/{draft.reference.connector_id}", "GET")
            await authorized(f"/sources/{draft.reference.source_id}", "GET")
            def execute():
                with factory() as db:
                    return fetch_bound_sample(db, draft, ApprovedProbeRoute(base + "/events", "127.0.0.1"))
            sample = await anyio.to_thread.run_sync(execute)
            with factory() as db:
                return sample.candidates(db)

        async def apply(draft):
            nonlocal topology
            # Exact fixture-only effect approval; no user-controlled grant or
            # general-purpose approval mechanism is introduced.
            if sample is None or draft.reference != created_reference:
                raise TopologyRejected()
            expected = TopologyDraft.model_validate({
                "reference": created_reference, "stream": {"mode": "create", "name": "wire stream",
                    "polling_interval": 60, "selection": {"event_array_path": "$.items", "event_root_path": "$"}},
                "routes": [{"name": name, "failure_policy": "LOG_AND_CONTINUE",
                    "destination": {"mode": "syslog", "name": name + " sink",
                        "destination_type": "SYSLOG_UDP", "host": "127.0.0.1", "port": 5514+i}}
                    for i, name in enumerate(("raw", "normalized"))]})
            if draft != expected:
                raise TopologyRejected()
            request = await authorized("/streams/")
            await authorized("/destinations/")
            await authorized("/routes/")
            def execute():
                review = review_disabled_topology(factory, draft, request=request, sample=sample)
                return apply_reviewed_disabled_topology(factory, draft, request=request, review=review, sample=sample)
            topology = await anyio.to_thread.run_sync(execute)
            return topology

        def wire(value):
            return TypeAdapter(type(value)).dump_python(value, mode="json")

        def transform_intent(receipt):
            absent = {"mapping": None, "enrichment": None}
            return {"reference": wire(created_reference), "stream_id": receipt["stream_id"],
                "stream_updated_at": receipt["stream_revision"], "revision": absent,
                "global_mapping": {"event_id": "$.id", "email": "$.email"},
                "global_enrichment": {"fields": {"tag": "global"}, "override_policy": "KEEP_EXISTING"},
                "routes": [{"route_id": r["route_id"], "route_updated_at": r["route_revision"],
                    "revision": absent, **({"mapping": {"mode": "replace", "fields": {"message": "$.message", "email": "$.email"}},
                    "enrichment": {"mode": "replace", "config": {"fields": {"tag": "route"}, "override_policy": "KEEP_EXISTING"}}} if i else {})}
                    for i, r in enumerate(receipt["routes"])]}

        def governance_intent(receipt, tr):
            empty = {"protection": [], "classification": [], "policy": []}
            global_rules = {"protection": [{"field_path": "$.email", "sensitivity_class": "pii", "protection_mode": "full_mask"}],
                "classification": [{"name": "global classification", "sensitivity_class": "pii", "classification_level": "CONFIDENTIAL"}],
                "policy": [{"name": "global audit", "sensitivity_class": "pii", "action_type": "audit_only"}]}
            route_rules = {"protection": [{"field_path": "$.email", "sensitivity_class": "pii", "protection_mode": "drop_field"}],
                "classification": [{"name": "route classification", "sensitivity_class": "pii", "classification_level": "RESTRICTED"}],
                "policy": [{"name": "route quarantine", "classification_level": "RESTRICTED", "action_type": "quarantine"}]}
            return {"reference": wire(created_reference), "stream_id": receipt["stream_id"],
                "stream_updated_at": receipt["stream_revision"], "transform": tr["revision"], "inventory": empty,
                "create": global_rules, "routes": [{"route_id": r["route_id"], "route_updated_at": r["route_revision"],
                    "transform": tr["effective"][i]["revision"], "inventory": empty,
                    **({"create": route_rules, "acknowledge_inherited_replacement": list(gp.FAMILIES)} if i else {})}
                    for i, r in enumerate(receipt["routes"])]}

        def preview_intent(receipt, index):
            r = receipt["routes"][index]
            return {"reference": wire(created_reference), "stream_id": receipt["stream_id"],
                "stream_updated_at": receipt["stream_revision"], "route_id": r["route_id"],
                "route_updated_at": r["route_revision"], "destination_id": r["destination_id"],
                "destination_updated_at": r["destination_revision"], "max_events": 5}

        async def configure_transform(draft):
            nonlocal transformed
            if topology is None or draft != tp.TransformDraft.model_validate_json(json.dumps(transform_intent(wire(topology)))):
                raise TopologyRejected()
            request = await authorized(f"/runtime/streams/{draft.stream_id}/mapping-ui/save")
            for r in draft.routes:
                if r.mapping is not None:
                    await authorized(f"/runtime/routes/{r.route_id}/mapping-ui/save")
                if r.enrichment is not None:
                    await authorized(f"/runtime/routes/{r.route_id}/enrichment-ui/save")
            def execute():
                review = tp.review_transform(factory, draft, request=request)
                return tp.apply_reviewed_transform(factory, draft, request=request, review=review)
            transformed = await anyio.to_thread.run_sync(execute)
            return transformed

        async def configure_governance(draft):
            nonlocal governed
            if transformed is None or draft != gp.GovernanceDraft.model_validate_json(json.dumps(governance_intent(wire(topology), wire(transformed)))):
                raise TopologyRejected()
            request = None
            for scope, scope_id, bundle in [("streams", draft.stream_id, draft.create),
                    *(("routes", r.route_id, r.create) for r in draft.routes)]:
                for family in gp.FAMILIES:
                    if getattr(bundle, family):
                        request = await authorized(f"/runtime/{scope}/{scope_id}/{family}-rules")
            def execute():
                review = gp.review_governance(factory, draft, request=request)
                return gp.apply_reviewed_governance(factory, draft, request=request, review=review)
            governed = await anyio.to_thread.run_sync(execute)
            return governed

        async def preview(ref):
            if governed is None or ref not in [SavedRoutePreviewReference.model_validate_json(
                    json.dumps(preview_intent(wire(topology), i))) for i in range(2)]:
                raise TopologyRejected()
            for path in (f"/streams/{ref.stream_id}", f"/routes/{ref.route_id}", f"/destinations/{ref.destination_id}"):
                await authorized(path, "GET")
            def execute():
                with factory() as db:
                    sample._check(db)
                    payload = _bounded_payload(sample._result)
                evidence = preview_saved_route(factory, ref, payload)
                previews[ref.route_id] = evidence
                return RoutePreviewSummary(route_id=ref.route_id,
                    preview_event_count=evidence.result.preview_event_count,
                    preview_message_count=len(evidence.result.preview_messages),
                    delivery_allowed=evidence.result.delivery_allowed)
            return await anyio.to_thread.run_sync(execute)

        server = MCPServer("DataRelay Control configuration fixture")
        register_configuration_tools(server, create_connector=create, discover=discover, apply_topology=apply)
        register_processing_tools(server, apply_transform=configure_transform, apply_governance=configure_governance, preview=preview)
        probe = server.streamable_http_app(streamable_http_path="/mcp", json_response=True,
                                          stateless_http=True, max_request_body_size=16 * 1024, host="127.0.0.1")
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
                uv = uvicorn.Server(uvicorn.Config(probe, log_level="warning", access_log=False))
                worker = threading.Thread(target=uv.run, kwargs={"sockets": [sock]}, daemon=True)
                worker.start()
                try:
                    deadline = time.monotonic() + 10
                    while not uv.started and worker.is_alive() and time.monotonic() < deadline:
                        time.sleep(.02)
                    assert uv.started
                    async def exercise():
                        async with streamable_http_client(f"http://127.0.0.1:{port}/mcp") as (read, write):
                            async with ClientSession(read, write) as session:
                                await session.initialize()
                                assert {t.name for t in (await session.list_tools()).tools} == {
                                    "create_http_connector", "discover_http_source", "apply_disabled_topology",
                                    "configure_transform", "configure_governance", "preview_saved_processing"}
                                created = await session.call_tool("create_http_connector", {
                                    "draft": {"name": "wire source", "base_url": base}})
                                assert not created.is_error, created
                                ref = created.structured_content
                                found = await session.call_tool("discover_http_source", {
                                    "draft": {"reference": ref, "endpoint": "/events"}})
                                assert not found.is_error, found
                                assert any(p["path"] == "$.items" for p in found.structured_content["record_paths"])
                                draft = {"reference": ref, "stream": {"mode": "create", "name": "wire stream",
                                    "polling_interval": 60, "selection": {"event_array_path": "$.items", "event_root_path": "$"}},
                                    "routes": [{"name": name, "failure_policy": "LOG_AND_CONTINUE",
                                        "destination": {"mode": "syslog", "name": name + " sink",
                                            "destination_type": "SYSLOG_UDP", "host": "127.0.0.1", "port": 5514+i}}
                                        for i, name in enumerate(("raw", "normalized"))]}
                                result = await session.call_tool("apply_disabled_topology", {"draft": draft})
                                assert not result.is_error, result
                                assert result.structured_content["persisted"] and not result.structured_content["activated"]
                                assert (await session.call_tool("apply_disabled_topology", {"draft": draft})).is_error
                                topology_receipt = result.structured_content
                                tr = await session.call_tool("configure_transform", {"draft": transform_intent(topology_receipt)})
                                assert not tr.is_error, tr
                                assert [r["processing_status"] for r in tr.structured_content["effective"]] == ["Inherited", "Overridden"]
                                gov = await session.call_tool("configure_governance", {"draft": governance_intent(topology_receipt, tr.structured_content)})
                                assert not gov.is_error, gov
                                assert len(gov.structured_content["created"]) == 6
                                for index in range(2):
                                    pr = await session.call_tool("preview_saved_processing", {"reference": preview_intent(topology_receipt, index)})
                                    assert not pr.is_error, pr
                                    assert pr.structured_content["delivery_allowed"] is (index == 0)
                                    assert not pr.structured_content["delivery_performed"]
                                return topology_receipt
                    receipt = asyncio.run(exercise())
                finally:
                    uv.should_exit = True
                    worker.join(10)
                    assert not worker.is_alive()
            a, b = [previews[r["route_id"]].result for r in receipt["routes"]]
            assert a.mapped_events[0]["event_id"] == 0
            assert b.mapped_events[0]["message"] == "fixture"
            assert a.stage_previews["classification"][0]["classification_level"] == "CONFIDENTIAL"
            assert b.stage_previews["classification"][0]["classification_level"] == "RESTRICTED"
            assert a.preview_messages and not b.preview_messages
            assert paths == ["/events"]
            readback = client.get(prefix + f"/streams/{receipt['stream_id']}", headers=headers)
            assert readback.status_code == 200 and readback.json()["status"] == "STOPPED"
            with factory() as db:
                assert len(db.scalars(select(Stream)).all()) == 1
                assert len(db.scalars(select(Route)).all()) == 2
                assert all(not row.enabled for row in db.scalars(select(Route)))
                assert all(not row.enabled for row in db.scalars(select(Destination)))
                assert db.scalar(select(Checkpoint)) is None
                assert set(db.scalars(select(AuditLog.actor_username))) == {"configuration-wire-operator"}
        finally:
            source_server.shutdown()
            source_server.server_close()
            source_thread.join(3)
            reset_login_throttle_for_tests()
