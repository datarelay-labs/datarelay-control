"""Private PostgreSQL and actual product JWT, no public mount."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import secrets
from threading import Barrier
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from starlette.requests import Request

from app.auth.jwt_service import issue_access_token
from app.database import SessionLocal
from app.native_mcp.admission import AdmissionPolicy
from app.native_mcp.browser_consent import BrowserConsent, requests
from app.native_mcp.browser_consent_http import build_browser_consent_probe
from app.native_mcp.client_registry import ClientRegistry
from app.native_mcp.consent_contract import ConsentRequest
from app.native_mcp.grant_store import GrantStore, GrantRejected, Lifetime, grant_metadata, grants, pkce_s256
from app.native_mcp.product_authority import ProductAuthority
from app.platform_admin.models import PlatformUser
from tests.conftest import _guard_destructive_db_ops

ISSUER="https://control.fixture.invalid"
RESOURCE=ISSUER+"/mcp"
REDIRECT="https://client.fixture.invalid/cb?context=original"
VERIFIER="a"*43

@pytest.fixture
def flow(db_session,db_engine,test_db_url):
    _guard_destructive_db_ops(test_db_url)
    assert db_engine.url.database=="gdc_pytest"
    user=PlatformUser(username="browser-consent-fixture",password_hash="fixture",role="VIEWER",
                      status="ACTIVE",token_version=1)
    db_session.add(user)
    db_session.commit()
    def jwt():
        return issue_access_token(username=user.username,user_id=user.id,role=user.role,token_version=1)[0]
    token=jwt()
    def human(value=token):
        return Request({"type":"http","headers":[(b"authorization",("Bearer "+value).encode())]})
    authority=ProductAuthority(SessionLocal)
    enabled=[True]
    grant_metadata.create_all(db_engine)
    store=GrantStore(db_engine,issuer=ISSUER,resource=RESOURCE,lifetime=Lifetime(30,60,300),
                     current_identity=authority.current_identity,enabled=lambda:enabled[0])
    registry=ClientRegistry(db_engine,issuer=ISSUER,resource=RESOURCE,
        approve_metadata=lambda _:True,admission_policy=AdmissionPolicy(60,100,100,100,8,30))
    client=registry.register_public(json.dumps({"client_name":"Fixture Client","redirect_uris":[REDIRECT]}).encode())
    binding=ConsentRequest(client.client_id,REDIRECT,RESOURCE,pkce_s256(VERIFIER),"fixture-state",
                           client_revision=client.revision)
    proof=secrets.token_urlsafe(32)
    def service():
        return BrowserConsent(store=store,authority=authority,lifetime=120,capacity=2)
    try:
        yield service,registry,binding,proof,human,jwt,token,enabled
    finally:
        grant_metadata.drop_all(db_engine)


def test_browser_request_review_and_atomic_issue(flow,db_engine):
    make,_,binding,proof,human,jwt,_,_=flow
    ref=make().begin(binding,browser_proof=proof)
    with db_engine.connect() as conn:
        row=conn.execute(select(requests)).one()
        assert ref not in repr(row) and proof not in repr(row)
    with pytest.raises(GrantRejected):
        make().complete(human(),reference=ref,browser_proof=proof,approved=True)
    view=make().review(human(),reference=ref,browser_proof=proof)
    assert view["client_name"]=="Fixture Client" and view["redirect_uri"]==REDIRECT
    for wrong, browser in [(human(jwt()),proof),(human(),secrets.token_urlsafe(32))]:
        with pytest.raises(GrantRejected):
            make().complete(wrong,reference=ref,browser_proof=browser,approved=True)
    url=make().complete(human(),reference=ref,browser_proof=proof,approved=True)
    fields=parse_qs(urlsplit(url).query)
    assert fields["state"]==[binding.state] and fields["iss"]==[ISSUER] and fields["context"]==["original"]
    store=make().store
    pair=store.exchange_code(fields["code"][0],client_id=binding.client_id,
        redirect_uri=REDIRECT,resource=RESOURCE,verifier=VERIFIER)
    assert store.verify_access(pair.access_token).identity.role=="VIEWER"
    with pytest.raises(GrantRejected):
        make().complete(human(),reference=ref,browser_proof=proof,approved=True)


def test_concurrent_completion_one_grant(flow,db_engine):
    make,_,binding,proof,human,*_=flow
    ref=make().begin(binding,browser_proof=proof)
    make().review(human(),reference=ref,browser_proof=proof)
    barrier=Barrier(2)
    def call():
        barrier.wait(timeout=5)
        try:
            return make().complete(human(),reference=ref,browser_proof=proof,approved=True)
        except GrantRejected:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs=[pool.submit(call) for _ in range(2)]
        results=[job.result(timeout=15) for job in jobs]
    assert results.count(None)==1
    with db_engine.connect() as conn:
        assert len(conn.execute(select(grants)).all())==1


def test_denial_capacity_expiry_and_revocation(flow,db_engine):
    make,registry,binding,proof,human,*_=flow
    first=make().begin(binding,browser_proof=proof)
    second=make().begin(binding,browser_proof=proof)
    with pytest.raises(GrantRejected):
        make().begin(binding,browser_proof=proof)
    make().review(human(),reference=first,browser_proof=proof)
    denied=make().complete(human(),reference=first,browser_proof=proof,approved=False)
    assert parse_qs(urlsplit(denied).query)["error"]==["access_denied"]
    third=make().begin(binding,browser_proof=proof)
    with db_engine.begin() as conn:
        conn.execute(update(requests).values(expires_at=0))
    with pytest.raises(GrantRejected):
        make().review(human(),reference=second,browser_proof=proof)
    fourth=make().begin(binding,browser_proof=proof)
    make().review(human(),reference=fourth,browser_proof=proof)
    assert registry.revoke_client(binding.client_id,authorize_revocation=lambda:True)
    with pytest.raises(GrantRejected):
        make().complete(human(),reference=fourth,browser_proof=proof,approved=True)
    with db_engine.connect() as conn:
        assert not conn.execute(select(grants)).all()


def test_failed_issue_rolls_back_consumption(flow,db_engine,monkeypatch):
    make,_,binding,proof,human,*_=flow
    service=make()
    ref=service.begin(binding,browser_proof=proof)
    service.review(human(),reference=ref,browser_proof=proof)
    original=service.store._start_code_in_transaction
    def fail(conn,**kwargs):
        original(conn,**kwargs)
        raise RuntimeError("fixture failure before commit")
    monkeypatch.setattr(service.store,"_start_code_in_transaction",fail)
    with pytest.raises(RuntimeError):
        service.complete(human(),reference=ref,browser_proof=proof,approved=True)
    with db_engine.connect() as conn:
        assert not conn.execute(select(grants)).all()
        assert len(conn.execute(select(requests)).all())==1
    monkeypatch.setattr(service.store,"_start_code_in_transaction",original)
    assert "code=" in service.complete(human(),reference=ref,browser_proof=proof,approved=True)


def test_http_origin_and_bearer_and_redirect(flow):
    make,registry,binding,_,_,_,token,_=flow
    app=build_browser_consent_probe(service=make(),registry=registry,origin=ISSUER)
    with TestClient(app,base_url=ISSUER) as browser, TestClient(app,base_url=ISSUER) as other:
        params={"client_id":binding.client_id,"redirect_uri":REDIRECT,"response_type":"code",
                "code_challenge":binding.challenge,"code_challenge_method":"S256","state":binding.state,
                "scope":binding.scope,"resource":RESOURCE}
        start=browser.get("/authorize",params=params,follow_redirects=False)
        assert start.status_code==303
        ref=urlsplit(start.headers["location"]).fragment
        assert start.headers["location"]==ISSUER+"/consent#"+ref
        assert "httponly" in start.headers["set-cookie"].lower() and "secure" in start.headers["set-cookie"].lower()
        headers={"Origin":ISSUER,"Authorization":"Bearer "+token}
        body={"reference":ref}
        assert other.post("/consent/review",data=body,headers=headers).status_code==403
        assert browser.post("/consent/review",data=body,headers={"Origin":ISSUER}).status_code==403
        assert browser.post("/consent/review",data=body,headers=headers|{"Origin":"https://other.invalid"}).status_code==403
        assert browser.post("/consent/review",data=body,headers=headers).json()["client_name"]=="Fixture Client"
        complete=browser.post("/consent/complete",data=body|{"decision":"approve"},headers=headers)
        assert complete.status_code==200
        url=complete.json()["redirect_uri"]
        assert url.startswith(REDIRECT+"&code=") and token not in url
        assert complete.headers["cache-control"]=="no-store"
        assert browser.post("/consent/complete",data=body|{"decision":"approve"},headers=headers).status_code==403
