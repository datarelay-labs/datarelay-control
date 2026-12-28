"""Real MCP SDK -> existing Control REST read, isolated fixture binding only.

The test binds a signed TEST product identity inside its fixture; no web JWT
is accepted at the MCP endpoint or forwarded from an MCP caller. Resource
OAuth binding and public mount remain separate production design gates.
"""
import asyncio
import socket
import threading
import time

import anyio
import uvicorn
from tests.conftest import db_session, reset_db, db_engine, test_db_url, project_root
from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app.auth.jwt_service import issue_access_token
from app.config import settings
from app.connectors.models import Connector
from app.connectors.schemas import ConnectorRead
from app.main import app
from app.native_mcp.server import build_inventory_probe
from app.platform_admin.models import PlatformUser, PlatformUserMfa
from app.sources.models import Source


def test_actual_inventory_transport_rechecks_product_identity(db_session, monkeypatch):
    monkeypatch.setattr(settings, "REQUIRE_AUTH", True)
    monkeypatch.setattr(settings, "AUTH_DEV_HEADER_TRUST", False)
    user = PlatformUser(username="mcp-fixture-reader", password_hash="fixture",
                        role="VIEWER", status="ACTIVE", token_version=1)
    connector = Connector(name="PRIVATE_SENTINEL_NAME", description="PRIVATE_SENTINEL_DESCRIPTION",
                          status="STOPPED")
    db_session.add_all([user, connector])
    db_session.flush()
    source = Source(connector_id=connector.id, source_type="HTTP_API_POLLING",
                    config_json={"base_url": "https://private-sentinel.invalid", "common_headers": {"X-Fixture": "PRIVATE_SENTINEL_HEADER"}},
                    auth_json={"auth_type": "bearer", "token": "PRIVATE_SENTINEL_TOKEN"})
    db_session.add(source)
    db_session.commit()
    uid, cid, sid = user.id, connector.id, source.id
    token, _ = issue_access_token(username=user.username, user_id=uid, role="VIEWER", token_version=1)
    headers = {"Authorization": "Bearer " + token}
    client = TestClient(app)
    path = settings.API_PREFIX.rstrip("/") + "/connectors/"
    observed = []

    def fetch():
        # All per-operation auth and actual catalog read happen in Control.
        response = client.get(path, headers=headers)
        observed.append(response.status_code)
        response.raise_for_status()
        return [ConnectorRead.model_validate(row) for row in response.json()]

    async def provider():
        return await anyio.to_thread.run_sync(fetch)

    probe = build_inventory_probe(provider)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(probe, log_level="warning", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            async def exercise():
                async with streamable_http_client(f"http://127.0.0.1:{port}/mcp") as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        assert [t.name for t in tools.tools] == ["list_connector_inventory"]
                        assert tools.tools[0].annotations.read_only_hint
                        async def call():
                            return await session.call_tool("list_connector_inventory", {})
                        async def denied(expected_status):
                            result = await call()
                            assert result.is_error
                            text = result.model_dump_json()
                            assert "PRIVATE_SENTINEL" not in text and token not in text
                            assert observed[-1] == expected_status
                        first = await call()
                        assert not first.is_error, first
                        assert observed[-1] == 200
                        assert first.structured_content == {"items": [
                            {"id": cid, "connector_type": "generic_http", "source_type": "HTTP_API_POLLING",
                             "source_id": sid, "stream_count": 0}], "total": 1, "next_offset": None}
                        assert "PRIVATE_SENTINEL" not in first.model_dump_json()
                        assert "private-sentinel" not in first.model_dump_json()
                        assert (await session.call_tool("deploy_stream", {"stream_id": 1})).is_error
                        assert (await session.call_tool("list_connector_inventory", {"limit": 101})).is_error
                        # Changes take effect even while the same MCP client stays connected.
                        headers.clear()
                        await denied(401)
                        headers["X-GDC-Role"] = "ADMINISTRATOR"
                        await denied(401)
                        headers.clear()
                        headers["Authorization"] = "Bearer " + token + "invalid"
                        await denied(401)
                        headers["Authorization"] = "Bearer " + token
                        user.role = "OPERATOR"
                        db_session.commit()
                        await denied(401)
                        user.role = "VIEWER"
                        user.token_version = 2
                        db_session.commit()
                        await denied(401)
                        refreshed, _ = issue_access_token(username=user.username, user_id=uid, role="VIEWER", token_version=2)
                        headers["Authorization"] = "Bearer " + refreshed
                        db_session.add(PlatformUserMfa(user_id=uid, required=True))
                        db_session.commit()
                        await denied(401)
                        verified, _ = issue_access_token(username=user.username, user_id=uid, role="VIEWER",
                                                          token_version=2, mfa_verified=True)
                        headers["Authorization"] = "Bearer " + verified
                        assert not (await call()).is_error
                        user.status = "DISABLED"
                        db_session.commit()
                        await denied(401)
            asyncio.run(exercise())
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()
            client.close()


def test_catalog_actual_control_api(db_session, monkeypatch):
    from app.native_mcp.catalog import Operation, ProviderPage, target_path
    from app.catalog_pagination import TOTAL_HEADER
    from app.native_mcp.server import build_catalog_probe
    from app.streams.models import Stream
    from app.destinations.models import Destination
    from app.routes.models import Route
    monkeypatch.setattr(settings, "REQUIRE_AUTH", True)
    monkeypatch.setattr(settings, "AUTH_DEV_HEADER_TRUST", False)
    user = PlatformUser(username="catalog-fixture-viewer", password_hash="fixture",
                        role="VIEWER", status="ACTIVE", token_version=1)
    connector = Connector(name="PRIVATE_SENTINEL", status="STOPPED")
    db_session.add_all([user,connector])
    db_session.flush()
    source = Source(connector_id=connector.id, source_type="HTTP_API_POLLING",
                    config_json={"base_url":"https://private-sentinel.invalid"},
                    auth_json={"auth_type":"bearer","token":"PRIVATE_SENTINEL"})
    db_session.add(source)
    db_session.flush()
    stream = Stream(connector_id=connector.id, source_id=source.id, name="PRIVATE_SENTINEL", enabled=True)
    destination = Destination(name="PRIVATE_SENTINEL", destination_type="SYSLOG_UDP",
                              config_json={"host":"private-sentinel.invalid","port":514}, enabled=True)
    db_session.add_all([stream,destination])
    db_session.flush()
    route = Route(stream_id=stream.id, destination_id=destination.id, name="PRIVATE_SENTINEL", enabled=True)
    db_session.add(route)
    db_session.commit()
    token,_ = issue_access_token(username=user.username,user_id=user.id,role=user.role,token_version=1)
    client = TestClient(app)
    observed = []
    def fetch(operation, offset=None, limit=None):
        params = {"page_offset": offset, "page_limit": limit} if limit is not None else {}
        response = client.get(target_path(operation, settings.API_PREFIX),
                              headers={"Authorization":"Bearer "+token}, params=params)
        observed.append((operation,response.status_code))
        response.raise_for_status()
        if operation is Operation.IDENTITY:
            return response.json()
        return ProviderPage(response.json(), int(response.headers[TOTAL_HEADER]))
    async def provider(operation, offset=None, limit=None):
        return await anyio.to_thread.run_sync(fetch,operation,offset,limit)
    probe = build_catalog_probe(provider)
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1",0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(probe,log_level="warning",access_log=False))
        thread = threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
        thread.start()
        try:
            deadline = time.monotonic()+10
            while not server.started and thread.is_alive() and time.monotonic()<deadline:
                time.sleep(.02)
            assert server.started
            expected = {
                "list_connector_inventory": (Operation.CONNECTORS,connector.id),
                "list_source_inventory": (Operation.SOURCES,source.id),
                "list_stream_inventory": (Operation.STREAMS,stream.id),
                "list_destination_inventory": (Operation.DESTINATIONS,destination.id),
                "list_route_inventory": (Operation.ROUTES,route.id),
            }
            async def exercise():
                async with streamable_http_client(f"http://127.0.0.1:{port}/mcp") as (read,write):
                    async with ClientSession(read,write) as session:
                        await session.initialize()
                        tools = (await session.list_tools()).tools
                        extra = {"get_control_capabilities","get_supported_types","list_template_inventory","get_product_knowledge","get_authoring_schema"}
                        assert {t.name for t in tools} == set(expected) | extra
                        assert all(t.annotations.read_only_hint for t in tools)
                        for name,(op,ident) in expected.items():
                            result = await session.call_tool(name,{})
                            assert not result.is_error,result
                            assert result.structured_content["items"][0]["id"] == ident
                            assert observed[-1] == (op,200)
                            assert "private-sentinel" not in result.model_dump_json().lower()
                            assert "PRIVATE_SENTINEL" not in result.model_dump_json()
                        result = await session.call_tool("get_control_capabilities",{})
                        assert not result.is_error,result
                        assert result.structured_content["role"] == "VIEWER"
                        assert result.structured_content["workspace_mutations"] is False
                        assert result.structured_content["configuration_mutations_exposed"] is False
                        assert not (await session.call_tool("get_supported_types",{})).is_error
                        templates = await session.call_tool("list_template_inventory",{})
                        assert not templates.is_error, templates
                        assert observed[-1] == (Operation.TEMPLATES,200)
                        from app.templates.registry import list_template_summaries
                        assert templates.structured_content["items"] == [
                            {k:r.model_dump()[k] for k in ("template_id","source_type","auth_type")}
                            for r in list_template_summaries()]
                        # Every inventory family uses upstream pagination, including
                        # the static template registry. Empty terminal pages are valid.
                        for name in [*expected,"list_template_inventory"]:
                            result = await session.call_tool(name,{"offset":1,"limit":1})
                            assert not result.is_error, result
                            assert len(result.structured_content["items"]) <= 1
                            if name != "list_template_inventory":
                                assert result.structured_content == {"items":[],"total":1,"next_offset":None}
                        knowledge = await session.call_tool("get_product_knowledge",{})
                        assert not knowledge.is_error, knowledge
                        assert knowledge.structured_content["execution_unit"] == "Stream"
                        assert knowledge.structured_content["write_tools_exposed"] is False
                        for name in knowledge.structured_content["schema_references"]:
                            schema = await session.call_tool("get_authoring_schema",{"name":name})
                            assert not schema.is_error, schema
                            assert schema.structured_content["name"] == name
                            assert schema.structured_content["executable"] is False
                        assert (await session.call_tool("get_authoring_schema",{"name":"unknown"})).is_error
                        assert (await session.call_tool("deploy_stream",{"stream_id":stream.id})).is_error
                        user.token_version = 2
                        db_session.commit()
                        for name in [*expected,*sorted(extra-{"get_authoring_schema"})]:
                            assert (await session.call_tool(name,{})).is_error
                            assert observed[-1][1] == 401
                        assert (await session.call_tool("get_authoring_schema",{"name":"stream_create"})).is_error
                        assert observed[-1][1] == 401
            asyncio.run(exercise())
        finally:
            server.should_exit = True
            thread.join(10)
            assert not thread.is_alive()
            client.close()


def test_sdk_resource_binding_with_isolated_control_principals(db_session, monkeypatch):
    """Real protected-resource middleware, test grant lookup, existing product RBAC."""
    import secrets
    import httpx2
    from mcp.server.auth.provider import AccessToken
    from app.native_mcp.catalog import Operation, ProviderPage, target_path
    from app.catalog_pagination import TOTAL_HEADER
    from app.native_mcp.server import build_resource_catalog_probe
    monkeypatch.setattr(settings, "REQUIRE_AUTH", True)
    monkeypatch.setattr(settings, "AUTH_DEV_HEADER_TRUST", False)
    viewer = PlatformUser(username="resource-fixture-viewer",password_hash="fixture",
                          role="VIEWER",status="ACTIVE",token_version=1)
    operator = PlatformUser(username="resource-fixture-operator",password_hash="fixture",
                            role="OPERATOR",status="ACTIVE",token_version=1)
    db_session.add_all([viewer,operator])
    db_session.commit()
    actors = {}
    for user in (viewer,operator):
        jwt,_ = issue_access_token(username=user.username,user_id=user.id,role=user.role,token_version=1)
        actors[str(user.id)] = jwt
    client = TestClient(app)
    observations = []
    issuer = "https://fixture-issuer.invalid"
    with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1",0))
        port = sock.getsockname()[1]
        resource = f"http://127.0.0.1:{port}/mcp"
        grants = {}
        def fixture_grant(user, **changes):
            opaque = secrets.token_urlsafe(32)
            values = dict(token=opaque, client_id="fixture-client-"+str(user.id),
                          scopes=["control.read"], expires_at=int(time.time())+120,
                          resource=resource,subject=str(user.id),
                          claims={"iss":issuer,"grant_id":"fixture-grant-"+str(user.id)})
            grants[opaque] = AccessToken(**(values | changes))
            return opaque
        viewer_grant = fixture_grant(viewer)
        operator_grant = fixture_grant(operator)
        wrong_resource = fixture_grant(viewer, resource="https://other-fixture.invalid/mcp")
        missing_scope = fixture_grant(viewer, scopes=[])
        expired = fixture_grant(viewer, expires_at=int(time.time())-10)
        wrong_issuer = fixture_grant(viewer, claims={"iss":"https://other-issuer.invalid","grant_id":"fixture"})
        missing_subject = fixture_grant(viewer, subject=None)
        missing_expiry = fixture_grant(viewer, expires_at=None)
        missing_grant_id = fixture_grant(viewer, claims={"iss":issuer})
        unavailable = secrets.token_urlsafe(32)
        class FixtureVerifier:
            async def verify_token(self, token):
                if token == unavailable:
                    raise RuntimeError("fixture authority unavailable")
                return grants.get(token)
        def fetch(principal, operation, offset, limit):
            assert principal.issuer == issuer and principal.resource == resource
            assert principal.client_id == "fixture-client-"+principal.subject
            assert principal.grant_id == "fixture-grant-"+principal.subject
            assert not hasattr(principal,"token")
            jwt = actors[principal.subject]
            params = {"page_offset":offset,"page_limit":limit} if limit is not None else {}
            response = client.get(target_path(operation,settings.API_PREFIX),
                                  headers={"Authorization":"Bearer "+jwt},params=params)
            observations.append((principal.subject,operation,response.status_code))
            response.raise_for_status()
            if operation is Operation.IDENTITY:
                return response.json()
            return ProviderPage(response.json(),int(response.headers[TOTAL_HEADER]))
        async def provider(principal,operation,offset,limit):
            return await anyio.to_thread.run_sync(fetch,principal,operation,offset,limit)
        probe = build_resource_catalog_probe(verifier=FixtureVerifier(),provider=provider,
                                              issuer_url=issuer,resource_url=resource)
        server = uvicorn.Server(uvicorn.Config(probe,log_level="warning",access_log=False))
        thread = threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
        thread.start()
        try:
            deadline=time.monotonic()+10
            while not server.started and thread.is_alive() and time.monotonic()<deadline:
                time.sleep(.02)
            assert server.started
            async def exercise():
                async with httpx2.AsyncClient(timeout=5) as raw:
                    metadata = await raw.get(f"http://127.0.0.1:{port}/.well-known/oauth-protected-resource/mcp")
                    assert metadata.status_code == 200, metadata.text
                    assert metadata.json()["resource"] == resource
                    assert metadata.json()["authorization_servers"] == [issuer]
                    init = {"jsonrpc":"2.0","id":1,"method":"initialize",
                            "params":{"protocolVersion":"2025-11-25","capabilities":{},
                                      "clientInfo":{"name":"fixture","version":"1"}}}
                    for bearer,status in [(None,401),(wrong_resource,401),(missing_scope,403),
                        (expired,401),(wrong_issuer,401),(missing_subject,401),(missing_expiry,401),
                        (missing_grant_id,401),(unavailable,401),("unregistered-fixture",401)]:
                        headers={"Accept":"application/json, text/event-stream"}
                        if bearer:
                            headers["Authorization"]="Bearer "+bearer
                        res=await raw.post(resource,json=init,headers=headers)
                        assert res.status_code==status,(res.status_code,status)
                    assert not observations
                async def get_role(bearer,expected_role):
                    async with httpx2.AsyncClient(headers={"Authorization":"Bearer "+bearer},timeout=10) as http:
                        async with streamable_http_client(resource,http_client=http) as (read,write):
                            async with ClientSession(read,write) as session:
                                await session.initialize()
                                result=await session.call_tool("get_control_capabilities",{})
                                assert not result.is_error,result
                                assert result.structured_content["role"]==expected_role
                                assert result.structured_content["configuration_mutations_exposed"] is False
                                assert (await session.call_tool("list_connector_inventory",{})).structured_content["total"]==0
                                if expected_role=="VIEWER":
                                    viewer.token_version=2
                                    db_session.commit()
                                    denied=await session.call_tool("get_control_capabilities",{})
                                    assert denied.is_error and observations[-1][2]==401
                await get_role(viewer_grant,"VIEWER")
                await get_role(operator_grant,"OPERATOR")
                assert {row[0] for row in observations}=={str(viewer.id),str(operator.id)}
                del grants[operator_grant]
                async with httpx2.AsyncClient(timeout=5) as raw:
                    res=await raw.post(resource,json=init,headers={"Authorization":"Bearer "+operator_grant,
                        "Accept":"application/json, text/event-stream"})
                    assert res.status_code==401
            asyncio.run(exercise())
        finally:
            server.should_exit=True
            thread.join(10)
            assert not thread.is_alive()
            client.close()


def test_persistent_grant_resource_catalog(db_session, db_engine, test_db_url, monkeypatch):
    """Unpublished SDK resource server, durable grants, actual product read path."""
    import httpx2
    from tests.conftest import _guard_destructive_db_ops
    from app.native_mcp.grant_store import GrantStore, Identity, Lifetime, grant_metadata, pkce_s256
    from app.native_mcp.grant_verifier import PersistentGrantVerifier
    from app.native_mcp.catalog import Operation, ProviderPage, target_path
    from app.catalog_pagination import TOTAL_HEADER
    from app.native_mcp.server import build_resource_catalog_probe
    _guard_destructive_db_ops(test_db_url)
    assert db_engine.url.database == "gdc_pytest"
    monkeypatch.setattr(settings, "REQUIRE_AUTH", True)
    monkeypatch.setattr(settings, "AUTH_DEV_HEADER_TRUST", False)
    user = PlatformUser(username="persistent-fixture-reader", password_hash="fixture",
                        role="VIEWER", status="ACTIVE", token_version=1)
    db_session.add(user)
    db_session.commit()
    subject = user.id
    identity = Identity(subject, 1, "VIEWER", False)
    jwt,_ = issue_access_token(username=user.username,user_id=subject,role="VIEWER",token_version=1)
    headers = {"Authorization":"Bearer "+jwt}
    client = TestClient(app)
    enabled = [True]
    issuer = "https://persistent-issuer.fixture.invalid"
    grant_metadata.create_all(db_engine)
    try:
        with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
            resource=f"http://127.0.0.1:{port}/mcp"
            def current_identity(bound):
                if bound != identity:
                    return False
                result=client.get(target_path(Operation.IDENTITY,settings.API_PREFIX),headers=headers)
                if result.status_code!=200:
                    return False
                data=result.json()
                return data["authenticated"] is True and data["must_change_password"] is False and data["role"]==bound.role
            def make_store():
                return GrantStore(db_engine,issuer=issuer,resource=resource,
                    lifetime=Lifetime(code=30,access=60,absolute=300),
                    current_identity=current_identity,enabled=lambda:enabled[0])
            store=make_store()
            def fetch(principal,operation,offset,limit):
                assert principal.subject==str(subject) and not hasattr(principal,"token")
                params={"page_offset":offset,"page_limit":limit} if limit is not None else {}
                response=client.get(target_path(operation,settings.API_PREFIX),headers=headers,params=params)
                response.raise_for_status()
                if operation is Operation.IDENTITY:
                    return response.json()
                return ProviderPage(response.json(),int(response.headers[TOTAL_HEADER]))
            async def provider(principal,operation,offset,limit):
                return await anyio.to_thread.run_sync(fetch,principal,operation,offset,limit)
            verifier="p"*43
            redirect="https://client.fixture.invalid/callback"
            def pair():
                value=store.start_code(identity=identity,client_id="fixture-client",redirect_uri=redirect,
                    registered_redirect_uri=redirect,challenge=pkce_s256(verifier),resource=resource,consented=True)
                return store.exchange_code(value,client_id="fixture-client",resource=resource,
                                            redirect_uri=redirect,verifier=verifier)
            first=pair()
            # Recreate the verifier and store after issuance: no in-memory grant cache.
            probe=build_resource_catalog_probe(verifier=PersistentGrantVerifier(make_store()),
                provider=provider,issuer_url=issuer,resource_url=resource)
            server=uvicorn.Server(uvicorn.Config(probe,log_level="warning",access_log=False))
            thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
            thread.start()
            try:
                deadline=time.monotonic()+10
                while not server.started and thread.is_alive() and time.monotonic()<deadline:
                    time.sleep(.02)
                assert server.started
                async def exercise():
                    async def successful(token):
                        async with httpx2.AsyncClient(headers={"Authorization":"Bearer "+token},timeout=10) as http:
                            async with streamable_http_client(resource,http_client=http) as (read,write):
                                async with ClientSession(read,write) as session:
                                    await session.initialize()
                                    result=await session.call_tool("get_control_capabilities",{})
                                    assert not result.is_error,result
                                    assert result.structured_content["role"]=="VIEWER"
                                    assert not result.structured_content["configuration_mutations_exposed"]
                    async def denied(token):
                        async with httpx2.AsyncClient(timeout=5) as http:
                            result=await http.post(resource,headers={"Authorization":"Bearer "+token,
                                "Accept":"application/json, text/event-stream"},
                                json={"jsonrpc":"2.0","id":1,"method":"initialize",
                                      "params":{"protocolVersion":"2025-11-25","capabilities":{},
                                                "clientInfo":{"name":"fixture","version":"1"}}})
                            assert result.status_code==401
                    await successful(first.access_token)
                    second=store.refresh(first.refresh_token,client_id="fixture-client",resource=resource)
                    await denied(first.access_token)
                    await successful(second.access_token)
                    enabled[0]=False
                    await denied(second.access_token)
                    enabled[0]=True
                    await successful(second.access_token)
                    store.revoke(second.refresh_token,client_id="fixture-client",resource=resource)
                    await denied(second.access_token)
                    third=pair()
                    await successful(third.access_token)
                    user.token_version=2
                    db_session.commit()
                    await denied(third.access_token)
                asyncio.run(exercise())
            finally:
                server.should_exit=True
                thread.join(10)
                assert not thread.is_alive()
    finally:
        client.close()
        grant_metadata.drop_all(db_engine)
