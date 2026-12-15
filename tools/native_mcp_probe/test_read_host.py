"""Composed optional SDK read host; private PostgreSQL and existing consent."""
from urllib.parse import parse_qs,urlsplit
import pytest
from fastapi.testclient import TestClient
from tests.conftest import db_session,reset_db,db_engine,test_db_url,project_root
from tests.test_native_mcp_browser_consent import flow,ISSUER,RESOURCE,REDIRECT,VERIFIER
from app.native_mcp.admission import AdmissionPolicy


def test_composed_read_host_browser_token_and_catalog(flow):
    from app.native_mcp.read_host import build_read_host
    from app.database import SessionLocal
    from app.native_mcp.grant_store import GrantStore
    from app.native_mcp.client_registry import ClientRegistry
    from app.native_mcp.browser_consent import BrowserConsent
    make,registry,binding,_,_,_,jwt,enabled=flow
    browser=make()
    # Both private test engines address the same disposable database.
    # Reuse the actual product engine object in the host composition.
    engine=SessionLocal.kw["bind"]
    store=GrantStore(engine,issuer=ISSUER,resource=RESOURCE,lifetime=browser.store.lifetime,
        current_identity=browser.authority.current_identity,enabled=lambda:enabled[0])
    registered=ClientRegistry(engine,issuer=ISSUER,resource=RESOURCE,
        approve_metadata=lambda _:False,admission_policy=AdmissionPolicy(60,100,100,100,8,30))
    service=BrowserConsent(store=store,authority=browser.authority,lifetime=120,capacity=2)
    with pytest.raises(ValueError):
        build_read_host(store=store,registry=registry,browser=service)
    app=build_read_host(store=store,registry=registered,browser=service)
    assert sum(r.path=="/authorize" for r in app.router.routes)==1
    with TestClient(app,base_url=ISSUER) as client:
        meta=client.get("/.well-known/oauth-authorization-server")
        assert meta.status_code==200 and meta.json()["scopes_supported"]==["control.read"]
        assert "registration_endpoint" not in meta.json()
        protected=client.get("/.well-known/oauth-protected-resource/mcp")
        assert protected.status_code==200 and protected.json()["resource"]==RESOURCE
        params={"client_id":binding.client_id,"redirect_uri":REDIRECT,"response_type":"code",
                "code_challenge":binding.challenge,"code_challenge_method":"S256",
                "state":binding.state,"scope":"control.read","resource":RESOURCE}
        rejected=client.get("/authorize",params=params|{"scope":"control.write"},follow_redirects=False)
        assert rejected.status_code==400
        start=client.get("/authorize",params=params,follow_redirects=False)
        assert start.status_code==303
        ref=urlsplit(start.headers["location"]).fragment
        headers={"Origin":ISSUER,"Authorization":"Bearer "+jwt}
        assert client.post("/consent/review",data={"reference":ref},headers=headers).status_code==200
        done=client.post("/consent/complete",data={"reference":ref,"decision":"approve"},headers=headers)
        assert done.status_code==200
        code=parse_qs(urlsplit(done.json()["redirect_uri"]).query)["code"][0]
        token=client.post("/token",data={"grant_type":"authorization_code","client_id":binding.client_id,
            "resource":RESOURCE,"redirect_uri":REDIRECT,"code":code,"code_verifier":VERIFIER})
        assert token.status_code==200 and token.json()["scope"]=="control.read"
        bearer=token.json()["access_token"]
        rpc_headers={"Authorization":"Bearer "+bearer,"Accept":"application/json, text/event-stream",
                    "Content-Type":"application/json"}
        def rpc(method,params=None):
            return client.post("/mcp",headers=rpc_headers,json={"jsonrpc":"2.0","id":1,
                "method":method,"params":params or {}})
        # Existing stateless SDK endpoint: real wire tools list and read.
        for header,value in (("Host","other.fixture.invalid"),("Origin","https://other.fixture.invalid")):
            rejected=client.post("/mcp",headers=rpc_headers|{header:value},
                json={"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}})
            assert rejected.status_code in (403,421)
        listed=rpc("tools/list")
        assert listed.status_code==200
        names={t["name"] for t in listed.json()["result"]["tools"]}
        assert "get_control_capabilities" in names
        assert not names & {"create_http_connector","deploy_reviewed_stream","approve","test_destination_delivery"}
        result=rpc("tools/call",{"name":"get_control_capabilities","arguments":{}})
        assert result.status_code==200 and result.json()["result"]["structuredContent"]["role"]=="VIEWER"
        enabled[0]=False
        assert rpc("tools/list").status_code in (401,403)
