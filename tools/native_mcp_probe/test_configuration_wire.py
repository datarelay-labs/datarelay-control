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
from app.native_mcp.configuration_tools import register_configuration_tools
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
            body = json.dumps({"items": [{"id": n, "message": "fixture"} for n in range(12)]}).encode()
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
            return await anyio.to_thread.run_sync(execute)

        server = MCPServer("DataRelay Control configuration fixture")
        register_configuration_tools(server, create_connector=create, discover=discover, apply_topology=apply)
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
                                    "create_http_connector", "discover_http_source", "apply_disabled_topology"}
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
                                return result.structured_content
                    receipt = asyncio.run(exercise())
                finally:
                    uv.should_exit = True
                    worker.join(10)
                    assert not worker.is_alive()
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
