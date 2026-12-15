"""Composed optional SDK read host; private PostgreSQL and existing consent."""
from urllib.parse import parse_qs,urlsplit
import pytest
from fastapi.testclient import TestClient
from tests.conftest import db_session,reset_db,db_engine,test_db_url,project_root
from tests.test_native_mcp_browser_consent import flow,ISSUER,RESOURCE,REDIRECT,VERIFIER
from app.native_mcp.admission import AdmissionPolicy


@pytest.mark.parametrize("mode", ["composed", "installed", "launcher"])
def test_composed_read_host_browser_token_and_catalog(flow, mode, tmp_path, monkeypatch, db_session):
    installed = mode != "composed"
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
    if installed:
        from app.config import settings
        from app.main import app as product
        from app.native_mcp.installed_read_host import build_installed_read_host
        monkeypatch.setattr(settings, "REQUIRE_AUTH", True)
        monkeypatch.setattr(settings, "AUTH_DEV_HEADER_TRUST", False)
        monkeypatch.setattr(settings, "GDC_ENABLE_IN_PROCESS_SCHEDULER", False)
        from tools.native_mcp_probe.test_installed_read_host import write_frontend_fixture
        write_frontend_fixture(tmp_path)
        if mode == "launcher":
            import json
            from app import main as product_main
            from app.auth.security import get_password_hash
            from app.platform_admin.models import PlatformUser
            from app.native_mcp.service import create_app
            from tools.native_mcp_probe.test_installed_read_host import install_values
            password = "Private-fixture-password-1!"
            user = db_session.query(PlatformUser).filter_by(username="browser-consent-fixture").one()
            user.password_hash = get_password_hash(password)
            db_session.commit()
            path = tmp_path / "install.json"
            path.write_text(json.dumps(install_values()))
            monkeypatch.setattr(product_main, "_FRONTEND_DIST", tmp_path)
            monkeypatch.delenv("CONTROL_MCP_INSTALL_CONFIG", raising=False)
            with pytest.raises(ValueError, match="explicit Control MCP"):
                create_app()
            monkeypatch.setenv("CONTROL_MCP_INSTALL_CONFIG", str(path))
            monkeypatch.setattr(settings, "REQUIRE_AUTH", False)
            with pytest.raises(ValueError, match="authentication must be enforced"):
                create_app()
            monkeypatch.setattr(settings, "REQUIRE_AUTH", True)
            app = create_app()
        else:
            app = build_installed_read_host(product=product,store=store,registry=registered,
                                            browser=service,frontend_dist=tmp_path)
    with TestClient(app,base_url=ISSUER) as client:
        if mode == "launcher":
            login = client.post(settings.API_PREFIX + "/auth/login",
                json={"username": "browser-consent-fixture", "password": password})
            assert login.status_code == 200
            jwt = login.json()["access_token"]
        if installed:
            assert client.get("/health").status_code == 200
            assert client.get("/consent").status_code == 200
            assert client.get("/register").status_code == 404
            assert client.get(settings.API_PREFIX + "/connectors/").status_code == 401
            assert client.get(settings.API_PREFIX + "/connectors/",
                              headers={"Authorization":"Bearer "+jwt}).status_code == 200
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
        if mode != "launcher":
            enabled[0]=False
            assert rpc("tools/list").status_code in ((404,) if installed else (401,403))
            if installed:
                assert client.get("/consent").status_code == 404
                assert client.get("/health").status_code == 200
        else:
            # The installed process requires an explicit enable config; revoke
            # existing grants through the same issuer (no product permission change).
            revoked = client.post("/revoke",data={"token":bearer,"client_id":binding.client_id,
                                                "resource":RESOURCE})
            assert revoked.status_code == 200
            assert rpc("tools/list").status_code in (401,403)
            assert client.get("/health").status_code == 200
