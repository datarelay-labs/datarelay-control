"""Isolated persistent consent binding; no production migration."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
import secrets

import pytest
from sqlalchemy import select
from app.native_mcp.consent_contract import ConsentRequest
from app.native_mcp.consent_store import ConsentStore, consents
from app.native_mcp.grant_store import Identity, GrantRejected, grant_metadata
from tests.conftest import _guard_destructive_db_ops

ISSUER="https://issuer.fixture.invalid"
RESOURCE="https://control.fixture.invalid/mcp"
ACTOR=Identity(7,1,"VIEWER",True)
BINDING=ConsentRequest("fixture-client","https://client.fixture.invalid/cb",RESOURCE,"a"*43,"fixture-state")

@pytest.fixture
def fixture_consent(db_engine,test_db_url):
    _guard_destructive_db_ops(test_db_url)
    assert db_engine.url.database=="gdc_pytest"
    grant_metadata.create_all(db_engine)
    now=[1000]
    current=[ACTOR]
    enabled=[True]
    session=secrets.token_urlsafe(32)
    def store():
        return ConsentStore(db_engine,issuer=ISSUER,resource=RESOURCE,lifetime=60,
            current_identity=lambda identity:identity==current[0],enabled=lambda:enabled[0],clock=lambda:now[0])
    try:
        yield store,session,now,current,enabled
    finally:
        grant_metadata.drop_all(db_engine)

def approve(store,session,**changes):
    return store.approve(**(dict(binding=BINDING,identity=ACTOR,session_proof=session,explicitly_approved=True)|changes))

def consume(store,receipt,session,**changes):
    return store.consume(**(dict(receipt=receipt,binding=BINDING,identity=ACTOR,session_proof=session)|changes))

def test_persistent_hash_only_and_single_use(fixture_consent,db_engine):
    make,session,_,_,_=fixture_consent
    receipt=approve(make(),session)
    with db_engine.connect() as c:
        row=c.execute(select(consents)).one()
        assert all(len(value)==64 for value in (row.digest,row.request_digest,row.session_digest))
        assert receipt not in repr(row) and session not in repr(row)
        assert BINDING.state not in repr(row)
    assert consume(make(),receipt,session)==ACTOR
    with pytest.raises(GrantRejected):
        consume(make(),receipt,session)

@pytest.mark.parametrize("field,value",[
    ("client_id","other"),("redirect_uri","https://other.fixture.invalid/cb"),
    ("resource",RESOURCE+"/other"),("challenge","b"*43),("state","other"),("scope","control.write"),("client_revision",2)])
def test_all_request_fields_bound(fixture_consent,field,value):
    make,session,_,_,_=fixture_consent
    receipt=approve(make(),session)
    with pytest.raises(GrantRejected):
        consume(make(),receipt,session,binding=replace(BINDING,**{field:value}))
    assert consume(make(),receipt,session)==ACTOR

def test_wrong_session_and_principal_do_not_consume(fixture_consent):
    make,session,_,current,_=fixture_consent
    receipt=approve(make(),session)
    with pytest.raises(GrantRejected):
        consume(make(),receipt,secrets.token_urlsafe(32))
    other=replace(ACTOR,subject=8)
    current[0]=other
    with pytest.raises(GrantRejected):
        consume(make(),receipt,session,identity=other)
    current[0]=ACTOR
    assert consume(make(),receipt,session)==ACTOR

@pytest.mark.parametrize("condition",["expiry","epoch","role","mfa","disabled","unavailable"])
def test_current_authority_and_expiry(fixture_consent,condition):
    make,session,now,current,enabled=fixture_consent
    receipt=approve(make(),session)
    store=make()
    if condition=="expiry": now[0]=1060
    elif condition=="epoch": current[0]=replace(ACTOR,token_epoch=2)
    elif condition=="role": current[0]=replace(ACTOR,role="OPERATOR")
    elif condition=="mfa": current[0]=replace(ACTOR,mfa_verified=False)
    elif condition=="disabled": enabled[0]=False
    else:
        def unavailable(_): raise RuntimeError("fixture unavailable")
        store.current_identity=unavailable
    with pytest.raises(GrantRejected):
        consume(store,receipt,session)

def test_no_approval_without_authority(fixture_consent):
    make,session,_,current,_=fixture_consent
    with pytest.raises(GrantRejected):
        approve(make(),session,explicitly_approved=False)
    with pytest.raises(GrantRejected):
        approve(make(),"invalid-session")
    current[0]=None
    with pytest.raises(GrantRejected):
        approve(make(),session)

def test_concurrent_consumption_single_winner(fixture_consent):
    make,session,_,_,_=fixture_consent
    receipt=approve(make(),session)
    barrier=Barrier(2)
    def call():
        barrier.wait(timeout=5)
        try: return consume(make(),receipt,session)
        except GrantRejected: return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(call) for _ in range(2)]
        results=[f.result(timeout=15) for f in futures]
    assert results.count(ACTOR)==1 and results.count(None)==1
