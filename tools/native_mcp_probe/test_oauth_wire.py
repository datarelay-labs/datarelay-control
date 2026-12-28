"""Unpublished OAuth wire contract with disposable consent and product identities."""
import asyncio
import json
import secrets
import socket
import threading
import time
from urllib.parse import parse_qs, urlsplit

import anyio
import httpx2
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from tests.conftest import db_session, reset_db, db_engine, test_db_url, project_root, _guard_destructive_db_ops

from app.auth.jwt_service import decode_token, TOKEN_TYPE_ACCESS
from app.auth.security import get_password_hash
from app.auth.login_throttle import reset_login_throttle_for_tests
from app.catalog_pagination import TOTAL_HEADER
from app.config import settings
from app.main import app
from app.native_mcp.catalog import Operation, ProviderPage, target_path, page_from_backend
from app.native_mcp.grant_store import GrantStore, Identity, Lifetime, GrantRejected, grant_metadata, pkce_s256
from app.native_mcp.consent_store import ConsentStore
from app.native_mcp.client_registry import ClientRegistry
from app.native_mcp.admission import AdmissionPolicy
from app.native_mcp.product_authority import ProductAuthority, ProductConsentAdapter
from app.database import SessionLocal
from starlette.requests import Request
from app.native_mcp.oauth_probe import RegisteredClient, ConsentRequest, build_oauth_issuer_probe
from app.native_mcp.product_dispatch import build_product_catalog_probe
from app.platform_admin.models import PlatformUser
from sqlalchemy import update

CLIENT="fixture-client"
REDIRECT="https://client.fixture.invalid/callback?context=fixture"
OTHER="other-fixture-client"
OTHER_REDIRECT="https://other.fixture.invalid/callback"
VERIFIER="f"*43


@pytest.mark.parametrize("url",[
    "http://client.fixture.invalid/cb","https://name@client.fixture.invalid/cb",
    "https://client.fixture.invalid/cb#fragment","https://client.fixture.invalid/cb?code=existing",
    "javascript:alert(1)","https://client.fixture.invalid/cb?state=existing",
])
def test_invalid_static_redirect(url):
    with pytest.raises(ValueError):
        RegisteredClient(CLIENT,(url,))


@pytest.mark.parametrize("mfa_required",[False,True])
def test_oauth_wire_to_resource_catalog(db_session, db_engine, test_db_url, monkeypatch, mfa_required):
    _guard_destructive_db_ops(test_db_url)
    assert db_engine.url.database == "gdc_pytest"
    monkeypatch.setattr(settings,"REQUIRE_AUTH",True)
    monkeypatch.setattr(settings,"AUTH_DEV_HEADER_TRUST",False)
    client=TestClient(app)
    reset_login_throttle_for_tests()
    username="oauth-wire-fixture-viewer"
    from tests.test_platform_user_totp_mfa import begin_enrollment, PASSWORD, MFA_KEY
    if mfa_required:
        monkeypatch.setattr(settings,"GDC_MFA_ENCRYPTION_KEY_HEX",MFA_KEY)
        user,_,recovery_codes,_=begin_enrollment(client,db_session,username=username)
    else:
        user=PlatformUser(username=username,password_hash=get_password_hash(PASSWORD),
                          role="VIEWER",status="ACTIVE",token_version=1)
        db_session.add(user)
        db_session.commit()
    path=settings.API_PREFIX.rstrip("/")+"/auth"
    login=client.post(path+"/login",json={"username":username,"password":PASSWORD})
    assert login.status_code==200, login.text
    response=login.json()
    if mfa_required:
        assert response["mfa_required"] is True
        assert "access_token" not in response and "refresh_token" not in response
        pending=client.get(path+"/whoami",headers={"Authorization":"Bearer "+response["challenge_token"]})
        assert pending.status_code==401
        verified=client.post(path+"/mfa/verify",json={
            "challenge_token":response["challenge_token"],"recovery_code":recovery_codes[0]})
        assert verified.status_code==200, verified.text
        response=verified.json()
    jwt=response["access_token"]
    claims=decode_token(jwt,expected_type=TOKEN_TYPE_ACCESS)
    assert claims.mfa_verified is mfa_required
    identity=Identity(claims.user_id,claims.token_version,claims.role,claims.mfa_verified)
    headers={"Authorization":"Bearer "+jwt}
    from app.connectors.models import Connector
    from app.sources.models import Source
    from app.streams.models import Stream
    from app.destinations.models import Destination
    from app.routes.models import Route
    connector=Connector(name="dispatch-fixture",status="STOPPED")
    db_session.add(connector)
    db_session.flush()
    source=Source(connector_id=connector.id,source_type="HTTP_API_POLLING",
        config_json={"base_url":"https://fixture.invalid"},auth_json={"auth_type":"no_auth"})
    destination=Destination(name="dispatch-fixture",destination_type="SYSLOG_UDP",
        config_json={"host":"fixture.invalid","port":514},enabled=True)
    db_session.add_all([source,destination])
    db_session.flush()
    stream=Stream(connector_id=connector.id,source_id=source.id,name="dispatch-fixture",enabled=True)
    db_session.add(stream)
    db_session.flush()
    route=Route(stream_id=stream.id,destination_id=destination.id,name="dispatch-fixture",enabled=True)
    db_session.add(route)
    db_session.flush()
    from app.logs.models import DeliveryLog
    db_session.add(DeliveryLog(connector_id=connector.id,stream_id=stream.id,route_id=route.id,
        destination_id=destination.id,stage="route_send_failed",level="ERROR",status="FAILED",
        message="private fixture error text",error_code="FIXTURE_FAILURE",
        payload_sample={"secret":"private fixture payload"}))
    # Separate stopped revision fixture; preserve the existing runtime fixture.
    from sqlalchemy import select
    from app.platform_admin import journal
    from app.platform_admin.config_entity_snapshots import serialize_stream_config
    from app.platform_admin.models import PlatformConfigVersion
    revision_stream=Stream(connector_id=connector.id,source_id=source.id,
        name="revision-fixture",enabled=False,status="STOPPED",polling_interval=300,
        config_json={"method":"GET","endpoint":"/revision"})
    db_session.add(revision_stream)
    db_session.flush()
    snapshot=serialize_stream_config(revision_stream)
    revision=journal.record_config_version(db_session,entity_type="STREAM_CONFIG",
        entity_id=revision_stream.id,entity_name="private fixture revision name",
        summary="private fixture summary",snapshot_before={**snapshot,"polling_interval":60},
        snapshot_after=snapshot)
    history=db_session.scalar(select(PlatformConfigVersion).where(PlatformConfigVersion.version==revision))
    revision_id, revision_stream_id = history.id, revision_stream.id
    db_session.commit()
    enabled=[True]
    grant_metadata.create_all(db_engine)
    try:
        with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
            issuer=f"http://127.0.0.1:{port}"
            resource=issuer+"/mcp"
            authority=ProductAuthority(SessionLocal)
            assert authority.current_identity(identity)
            def human_request(token):
                return Request({"type":"http","headers":[(b"authorization",("Bearer "+token).encode())]})
            assert authority.authenticate_human(human_request(jwt)).identity==identity
            for invalid in (response["refresh_token"], "invalid-bearer"):
                with pytest.raises(GrantRejected):
                    authority.authenticate_human(human_request(invalid))
            with pytest.raises(GrantRejected):
                authority.authenticate_human(Request({"type":"http","headers":[(b"x-gdc-role",b"ADMINISTRATOR")]}))
            with pytest.raises(GrantRejected):
                authority.authorize_read(identity,"connectors",offset=0,limit=1)
            with pytest.raises(GrantRejected):
                authority.authorize_read(identity,Operation.CONNECTORS,offset=0,limit=None)
            current_identity=authority.current_identity
            store=GrantStore(db_engine,issuer=issuer,resource=resource,
                lifetime=Lifetime(code=30,access=60,absolute=300),
                current_identity=current_identity,enabled=lambda:enabled[0])
            def make_consent():
                return ConsentStore(db_engine,issuer=issuer,resource=resource,lifetime=60,
                    current_identity=current_identity,enabled=lambda:enabled[0])
            async def consume(request,binding):
                # Each consent request carries an actual verified product JWT.
                # Browser navigation/consent UI remains unmounted.
                from functools import partial
                try:
                    return await anyio.to_thread.run_sync(partial(consent_adapter.consume,request,binding,
                        receipt=request.cookies.get("fixture_consent")))
                except GrantRejected:
                    return None
            registry=ClientRegistry(db_engine,issuer=issuer,resource=resource,
                approve_metadata=lambda metadata: metadata.client.redirect_uris==(REDIRECT,),
                admission_policy=AdmissionPolicy(300,2,100,100,8,30))
            metadata_document={"client_name":"fixture client","redirect_uris":[REDIRECT],
                "token_endpoint_auth_method":"none","grant_types":["authorization_code","refresh_token"],
                "response_types":["code"],"scope":"control.read"}
            cimd_id="https://client.fixture.invalid/oauth/client.json"
            if mfa_required:
                registry.import_cimd(cimd_id,json.dumps(metadata_document|{"client_id":cimd_id}).encode())
            consent_adapter=ProductConsentAdapter(authority,registry,make_consent())
            oauth=build_oauth_issuer_probe(store=store,clients=(RegisteredClient(OTHER,(OTHER_REDIRECT,)),),
                consume_consent=consume,lookup_client=registry.lookup,
                register_client=None if mfa_required else registry.register_public)
            probe=build_product_catalog_probe(store=store,authority=authority)
            # Only this ephemeral loopback ASGI app combines both route sets.
            probe.router.routes.extend(oauth.router.routes)
            server=uvicorn.Server(uvicorn.Config(probe,log_level="warning",access_log=False))
            thread=threading.Thread(target=server.run,kwargs={"sockets":[sock]},daemon=True)
            thread.start()
            try:
                deadline=time.monotonic()+10
                while not server.started and thread.is_alive() and time.monotonic()<deadline:
                    time.sleep(.02)
                assert server.started
                async def exercise():
                    async with httpx2.AsyncClient(timeout=10,follow_redirects=False) as http:
                        metadata=await http.get(issuer+"/.well-known/oauth-authorization-server")
                        assert metadata.status_code==200
                        info=metadata.json()
                        assert info["issuer"]==issuer and info["token_endpoint"]==issuer+"/token"
                        assert info["token_endpoint_auth_methods_supported"]==["none"]
                        assert info["code_challenge_methods_supported"]==["S256"]
                        if mfa_required:
                            assert "registration_endpoint" not in info
                            client_id=cimd_id
                        else:
                            assert info["registration_endpoint"]==issuer+"/register"
                            rejected=await http.post(issuer+"/register",json=metadata_document|{"redirect_uris":[OTHER_REDIRECT]})
                            assert rejected.status_code==400
                            registered=await http.post(issuer+"/register",json=metadata_document)
                            assert registered.status_code==201,registered.text
                            client_id=registered.json()["client_id"]
                            assert registered.json()["redirect_uris"]==[REDIRECT]
                            assert "client_secret" not in registered.json()
                        assert not info.get("client_id_metadata_document_supported")
                        assert registry.lookup(client_id).redirect_uris==(REDIRECT,)
                        protected=await http.get(issuer+"/.well-known/oauth-protected-resource/mcp")
                        assert protected.json()["resource"]==resource
                        params=dict(client_id=client_id,redirect_uri=REDIRECT,response_type="code",
                                    code_challenge=pkce_s256(VERIFIER),code_challenge_method="S256",
                                    scope="control.read",state=secrets.token_urlsafe(24),resource=resource)
                        denied=await http.get(issuer+"/authorize",params=params)
                        assert denied.status_code==403
                        assert "location" not in denied.headers
                        binding=ConsentRequest(client_id,REDIRECT,resource,params["code_challenge"],params["state"],client_revision=registry.lookup(client_id).revision)
                        receipt=consent_adapter.approve(human_request(jwt),binding,explicitly_approved=True)
                        cookie={"Cookie":"fixture_consent="+receipt,**headers}
                        wrong_session={"Cookie":"fixture_consent="+receipt}
                        assert (await http.get(issuer+"/authorize",params=params,headers=wrong_session)).status_code==403
                        sibling=client.post(path+"/login",json={"username":username,"password":PASSWORD})
                        assert sibling.status_code==200
                        if mfa_required:
                            sibling=client.post(path+"/mfa/verify",json={
                                "challenge_token":sibling.json()["challenge_token"],
                                "recovery_code":recovery_codes[1]})
                            assert sibling.status_code==200
                        sibling_jwt=sibling.json()["access_token"]
                        sibling_human=authority.authenticate_human(human_request(sibling_jwt))
                        assert sibling_human.identity==identity
                        assert sibling_human.proof!=authority.authenticate_human(human_request(jwt)).proof
                        wrong_session={"Cookie":"fixture_consent="+receipt,"Authorization":"Bearer "+sibling_jwt}
                        assert (await http.get(issuer+"/authorize",params=params,headers=wrong_session)).status_code==403
                        for changed,status in [
                            ({"redirect_uri":"https://unregistered.fixture.invalid/cb"},400),
                            ({"client_id":"unknown"},401),({"scope":"control.write"},400),
                            ({"resource":issuer+"/other"},400),({"code_challenge_method":"plain"},400),
                            ({"state":"wrong-state"},403),({"code_challenge":pkce_s256("z"*43)},403),
                        ]:
                            rejected=await http.get(issuer+"/authorize",params=params|changed,headers=cookie)
                            assert rejected.status_code==status,(changed,rejected.status_code)
                            assert "location" not in rejected.headers
                        authorized=await http.get(issuer+"/authorize",params=params,headers=cookie)
                        assert authorized.status_code==302, authorized.text
                        location=urlsplit(authorized.headers["location"])
                        assert (location.scheme,location.netloc,location.path)==("https","client.fixture.invalid","/callback")
                        fields=parse_qs(location.query)
                        assert fields["state"]==[params["state"]] and fields["iss"]==[issuer]
                        assert fields["context"]==["fixture"]
                        code=fields["code"][0]
                        assert (await http.get(issuer+"/authorize",params=params,headers=cookie)).status_code==403
                        payload=dict(grant_type="authorization_code",client_id=client_id,resource=resource,
                                     code=code,redirect_uri=REDIRECT,code_verifier=VERIFIER)
                        for changed,error in [
                            ({"client_id":OTHER,"redirect_uri":OTHER_REDIRECT},"invalid_grant"),
                            ({"code_verifier":"b"*43},"invalid_grant"),
                            ({"redirect_uri":OTHER_REDIRECT},"invalid_grant"),
                            ({"resource":issuer+"/other"},"invalid_target"),
                        ]:
                            bad=await http.post(issuer+"/token",data=payload|changed)
                            assert bad.status_code==400 and bad.json()["error"]==error
                            assert code not in bad.text
                        # Duplicate keys, oversize and wrong media type fail before exchange.
                        bad=await http.post(issuer+"/token",content="client_id=fixture-client&client_id=other",
                            headers={"Content-Type":"application/x-www-form-urlencoded"})
                        assert bad.status_code==400
                        bad=await http.post(issuer+"/token",content="x"*8193,
                            headers={"Content-Type":"application/x-www-form-urlencoded"})
                        assert bad.status_code==413
                        assert (await http.post(issuer+"/token",json=payload)).status_code==415
                        issued=await http.post(issuer+"/token",data=payload)
                        assert issued.status_code==200,issued.text
                        assert issued.headers["cache-control"]=="no-store"
                        pair=issued.json()
                        assert pair["scope"]=="control.read" and pair["token_type"]=="Bearer"
                        assert (await http.post(issuer+"/token",data=payload)).json()["error"]=="invalid_grant"
                        async def allowed(access):
                            async with httpx2.AsyncClient(headers={"Authorization":"Bearer "+access},timeout=10) as transport:
                                async with streamable_http_client(resource,http_client=transport) as (read,write):
                                    async with ClientSession(read,write) as session:
                                        await session.initialize()
                                        result=await session.call_tool("get_control_capabilities",{})
                                        assert not result.is_error,result
                                        assert result.structured_content["role"]==identity.role
                                        assert not result.structured_content["configuration_mutations_exposed"]
                        async def denied_access(access):
                            result=await http.post(resource,headers={"Authorization":"Bearer "+access,
                                "Accept":"application/json, text/event-stream"},json={
                                "jsonrpc":"2.0","id":1,"method":"initialize","params":{
                                "protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"fixture","version":"1"}}})
                            assert result.status_code==401
                        # Compare real SDK results with authenticated REST, then
                        # dispatch using only the MCP grant (no web JWT in provider).
                        async with httpx2.AsyncClient(headers={"Authorization":"Bearer "+pair["access_token"]},timeout=10) as transport:
                            async with streamable_http_client(resource,http_client=transport) as (read,write):
                                async with ClientSession(read,write) as session:
                                    await session.initialize()
                                    for operation in (Operation.CONNECTORS,Operation.SOURCES,Operation.STREAMS,
                                                      Operation.DESTINATIONS,Operation.ROUTES,Operation.TEMPLATES):
                                        rest=client.get(target_path(operation,settings.API_PREFIX),headers=headers,
                                            params={"page_offset":0,"page_limit":1})
                                        assert rest.status_code==200
                                        expected=page_from_backend(operation,ProviderPage(rest.json(),int(rest.headers[TOTAL_HEADER])),0,1)
                                        assert expected.total>=1
                                        name="list_"+operation.value.removesuffix("s")+"_inventory"
                                        result=await session.call_tool(name,{"offset":0,"limit":1})
                                        assert not result.is_error,result
                                        assert result.structured_content==expected.model_dump(mode="json")
                                    names={tool.name for tool in (await session.list_tools()).tools}
                                    assert {"validate_http_connector", "get_saved_http_connector_reference",
                                            "validate_http_discovery"} <= names
                                    assert {"list_configuration_revisions","preview_configuration_rollback",
                                            "get_saved_deployment_reference","preflight_saved_deployment",
                                            "plan_cross_product_http_onboarding","get_checkpoint_revision"} <= names
                                    assert not ({"apply_configuration_rollback","deploy_reviewed_stream",
                                                 "run_reviewed_stream_once","update_disabled_topology"} & names)
                                    cp=await session.call_tool("get_checkpoint_revision",{"stream_id":revision_stream_id})
                                    assert not cp.is_error,cp
                                    assert cp.structured_content=={"stream_id":revision_stream_id,"checkpoint_id":None,"updated_at":None}
                                    revision_query={"entity_type":"STREAM_CONFIG","entity_id":revision_stream_id,
                                                    "stream_id":revision_stream_id,"limit":1}
                                    history_result=await session.call_tool("list_configuration_revisions",{"query":revision_query})
                                    assert not history_result.is_error,history_result
                                    history_body=history_result.structured_content
                                    assert history_body["current_version"]==revision
                                    assert history_body["items"][0]["row_id"]==revision_id
                                    assert "private fixture" not in str(history_body)
                                    restore={k:v for k,v in revision_query.items() if k!="limit"}|{
                                        "source_version_row_id":revision_id,"expected_version":revision,
                                        "expected_updated_at":history_body["current_updated_at"],"target":"before"}
                                    rollback=await session.call_tool("preview_configuration_rollback",{"draft":restore})
                                    assert not rollback.is_error,rollback
                                    assert rollback.structured_content["before"]==300
                                    assert rollback.structured_content["after"]==60
                                    assert not rollback.structured_content["executable"]
                                    assert (await session.call_tool("preview_configuration_rollback",
                                        {"draft":restore|{"expected_version":revision+1}})).is_error
                                    deployment=await session.call_tool("get_saved_deployment_reference",
                                        {"selection":{"stream_id":stream.id,"selected_route_ids":[route.id]}})
                                    assert not deployment.is_error,deployment
                                    preflight=await session.call_tool("preflight_saved_deployment",
                                        {"reference":deployment.structured_content})
                                    assert not preflight.is_error,preflight
                                    assert not preflight.structured_content["deployment_ready"]
                                    assert "EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED" in preflight.structured_content["unverified_evidence"]
                                    onboarding=await session.call_tool("plan_cross_product_http_onboarding",
                                        {"candidate":{"connector":{"name":"wire-vendor","base_url":"https://fixture.invalid"},
                                                      "endpoint":"/events"}})
                                    assert not onboarding.is_error,onboarding
                                    assert onboarding.structured_content["code"]=="REVIEW_CANDIDATE"
                                    assert not onboarding.structured_content["link_required"]
                                    assert not onboarding.structured_content["network_tested"]
                                    assert "deploy_stream" not in names
                                    assert {"get_stream_runtime_health","get_stream_runtime_metrics","get_stream_runtime_logs"} <= names
                                    query={"stream_id":stream.id,"window":"1h","limit":10}
                                    health=await session.call_tool("get_stream_runtime_health",{"query":query})
                                    assert not health.is_error,health
                                    assert health.structured_content["stream_id"]==stream.id
                                    assert health.structured_content["summary"]["total_routes"]==1
                                    metrics=await session.call_tool("get_stream_runtime_metrics",{"query":query})
                                    assert not metrics.is_error,metrics
                                    assert metrics.structured_content["window_seconds"]==3600
                                    assert metrics.structured_content["stream_id"]==stream.id
                                    logs=await session.call_tool("get_stream_runtime_logs",{"query":query})
                                    assert not logs.is_error,logs
                                    assert logs.structured_content["total_returned"]==1
                                    assert logs.structured_content["logs"][0]["error_code"]=="FIXTURE_FAILURE"
                                    assert logs.structured_content["logs"][0]["route_id"]==route.id
                                    assert "message" not in logs.structured_content["logs"][0]
                                    assert "private fixture" not in str(logs.structured_content)
                                    rest=client.get(settings.API_PREFIX+f"/runtime/streams/{stream.id}/stats-health",
                                        headers=headers,params={"window":"1h","limit":10})
                                    assert rest.status_code==200
                                    assert health.structured_content["summary"]==rest.json()["health"]["summary"]
                                    assert (await session.call_tool("get_stream_runtime_health",
                                        {"query":query|{"stream_id":2147483647}})).is_error
                                    assert (await session.call_tool("get_stream_runtime_logs",
                                        {"query":query|{"limit":51}})).is_error

                                    invalid=await session.call_tool("validate_http_connector",{"draft":{
                                        "name":"wire-fixture", "base_url":"https://bad_host!"}})
                                    assert not invalid.is_error,invalid
                                    assert invalid.structured_content["code"]=="PRODUCT_VALIDATION_FAILED"
                                    corrected=await session.call_tool("validate_http_connector",{"draft":{
                                        "name":"wire-fixture", "base_url":"https://fixture.invalid/v1"}})
                                    assert not corrected.is_error,corrected
                                    assert corrected.structured_content["valid"]
                                    assert not corrected.structured_content["persisted"]
                                    assert not corrected.structured_content["network_tested"]
                                    ref_result=await session.call_tool("get_saved_http_connector_reference",
                                        {"connector_id":connector.id})
                                    assert not ref_result.is_error,ref_result
                                    ref=ref_result.structured_content
                                    assert ref["source_id"]==source.id
                                    assert set(ref)=={"connector_id","source_id","connector_updated_at",
                                                      "source_updated_at","source_type"}
                                    plan=await session.call_tool("validate_http_discovery",
                                        {"draft":{"reference":ref,"endpoint":"/events"}})
                                    assert not plan.is_error,plan
                                    stale=ref|{"source_updated_at":"2000-01-01T00:00:00Z"}
                                    assert (await session.call_tool("validate_http_discovery",
                                        {"draft":{"reference":stale,"endpoint":"/events"}})).is_error
                                    assert (await session.call_tool("get_saved_http_connector_reference",
                                        {"connector_id":2147483647})).is_error
                        await allowed(pair["access_token"])
                        refresh=dict(grant_type="refresh_token",client_id=client_id,resource=resource,
                                     refresh_token=pair["refresh_token"])
                        assert (await http.post(issuer+"/token",data=refresh|{"scope":"control.write"})).json()["error"]=="invalid_scope"
                        renewed=await http.post(issuer+"/token",data=refresh)
                        assert renewed.status_code==200
                        second=renewed.json()
                        await denied_access(pair["access_token"])
                        await allowed(second["access_token"])
                        # Actual current product account state is authoritative,
                        # independently of the web token and existing MCP proof.
                        for column, value, restore in (
                            ("status","DISABLED","ACTIVE"),
                            ("must_change_password",True,False),
                            ("role","VIEWER" if identity.role!="VIEWER" else "OPERATOR",identity.role),
                            ("token_version",identity.token_epoch+1,identity.token_epoch),
                        ):
                            with db_engine.begin() as conn:
                                conn.execute(update(PlatformUser).where(PlatformUser.id==identity.subject).values(**{column:value}))
                            try:
                                assert not authority.current_identity(identity)
                                await denied_access(second["access_token"])
                            finally:
                                with db_engine.begin() as conn:
                                    conn.execute(update(PlatformUser).where(PlatformUser.id==identity.subject).values(**{column:restore}))
                        await allowed(second["access_token"])
                        # Cross-client and unknown revocations disclose nothing.
                        revoke=dict(client_id=OTHER,resource=resource,token=second["refresh_token"])
                        assert (await http.post(issuer+"/revoke",data=revoke)).status_code==200
                        await allowed(second["access_token"])
                        revoke["client_id"]=client_id
                        assert (await http.post(issuer+"/revoke",data=revoke)).status_code==200
                        await denied_access(second["access_token"])
                        assert (await http.post(issuer+"/revoke",data=revoke|{"token":"unknown"})).status_code==200
                        assert (await http.post(issuer+"/register",json={})).status_code==(404 if mfa_required else 429)
                asyncio.run(exercise())
            finally:
                server.should_exit=True
                thread.join(10)
                assert not thread.is_alive()
    finally:
        client.close()
        reset_login_throttle_for_tests()
        grant_metadata.drop_all(db_engine)


def test_dispatch_route_dependencies_reviewed():
    from fastapi import routing
    from app.catalog_pagination import catalog_page
    from app.database import get_db, get_db_read_bounded
    from app.auth.role_guard import role_guard_middleware
    # Newer FastAPI versions retain included routers rather than flattening
    # them. Inspect effective dependencies, including include_router policy.
    iterator=getattr(routing,"iter_route_contexts",None)
    effective=list(iterator(app.routes)) if iterator else app.routes
    for operation in Operation:
        routes=[r for r in effective if getattr(r,"path",None)==target_path(operation,settings.API_PREFIX)
                and "GET" in (getattr(r,"methods",None) or set())]
        assert len(routes)==1
        dependencies=routes[0].dependant.dependencies
        expected=({get_db} if operation is Operation.IDENTITY else
                  {catalog_page} if operation in (Operation.CONNECTORS,Operation.TEMPLATES) else
                  {catalog_page,get_db_read_bounded})
        assert {d.call for d in dependencies}==expected
        assert all(not d.dependencies for d in dependencies)
    assert any(m.kwargs.get("dispatch") is role_guard_middleware for m in app.user_middleware)
