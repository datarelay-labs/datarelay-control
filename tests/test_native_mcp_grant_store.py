"""Persistent grant contract on the allowlisted disposable PostgreSQL catalog."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from sqlalchemy import select

from app.native_mcp.grant_store import (
    Binding, GrantRejected, GrantStore, Identity, Lifetime,
    grant_metadata, grants, proofs, pkce_s256,
)
from tests.conftest import _guard_destructive_db_ops

ISSUER = "https://issuer.fixture.invalid"
RESOURCE = "https://control.fixture.invalid/mcp"
REDIRECT = "https://client.fixture.invalid/callback"
CLIENT = "fixture-client"
ACTOR = Identity(7, 1, "VIEWER", True)
VERIFIER = "a" * 43
OTHER = "b" * 43

@pytest.fixture
def fixture_store(db_engine, test_db_url):
    _guard_destructive_db_ops(test_db_url)
    assert db_engine.url.database == "gdc_pytest"
    grant_metadata.create_all(db_engine)
    now = [1000]
    current = [ACTOR]
    enabled = [True]
    def make_store():
        return GrantStore(db_engine, issuer=ISSUER, resource=RESOURCE,
                          lifetime=Lifetime(code=30,access=60,absolute=300),
                          current_identity=lambda identity: identity == current[0],
                          enabled=lambda: enabled[0], clock=lambda: now[0])
    try:
        yield make_store, now, current, enabled
    finally:
        grant_metadata.drop_all(db_engine)


def code(store, **overrides):
    args = dict(identity=ACTOR, client_id=CLIENT, redirect_uri=REDIRECT,
                registered_redirect_uri=REDIRECT, challenge=pkce_s256(VERIFIER),
                resource=RESOURCE, consented=True)
    return store.start_code(**(args | overrides))


def exchange(store, value, **overrides):
    args = dict(client_id=CLIENT,resource=RESOURCE,redirect_uri=REDIRECT,verifier=VERIFIER)
    return store.exchange_code(value, **(args | overrides))


def rotate(store, value, **overrides):
    return store.refresh(value, **(dict(client_id=CLIENT,resource=RESOURCE) | overrides))


def test_pkce_rfc7636_vector():
    assert pkce_s256("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    for invalid in ("short","!"*43,"a"*129,None):
        with pytest.raises(GrantRejected):
            pkce_s256(invalid)


@pytest.mark.parametrize("changes", [
    {"consented":False},{"resource":"https://other.fixture.invalid/mcp"},
    {"registered_redirect_uri":"https://other.fixture.invalid/callback"},
    {"challenge":"a"*42},{"client_id":""},{"identity":replace(ACTOR,token_epoch=2)},
])
def test_invalid_consent_binding(fixture_store, changes):
    make,_,_,_ = fixture_store
    with pytest.raises(GrantRejected):
        code(make(), **changes)


def test_exchange_restart_hash_only_and_revocation(fixture_store,db_engine):
    make,_,_,_ = fixture_store
    first = make()
    authorization = code(first)
    pair = exchange(make(),authorization)
    bound = make().verify_access(pair.access_token)
    assert isinstance(bound,Binding) and bound.identity == ACTOR
    assert bound.resource == RESOURCE and bound.client_id == CLIENT and bound.scope == "control.read"
    with db_engine.connect() as conn:
        rows = conn.execute(select(proofs)).all()
        assert len(rows)==3
        assert all(len(row.digest)==64 and row.digest not in
                   {authorization,pair.access_token,pair.refresh_token} for row in rows)
        assert authorization not in repr(rows)
    assert pair.access_token not in repr(pair) and pair.refresh_token not in repr(pair)
    with pytest.raises(GrantRejected):
        exchange(make(),authorization)
    make().revoke(pair.refresh_token,client_id=CLIENT,resource=RESOURCE)
    with pytest.raises(GrantRejected):
        make().verify_access(pair.access_token)
    with pytest.raises(GrantRejected):
        rotate(make(),pair.refresh_token)


@pytest.mark.parametrize("changes", [
    {"client_id":"other"},{"resource":"https://other.fixture.invalid/mcp"},
    {"redirect_uri":"https://other.fixture.invalid/callback"},{"verifier":OTHER},
])
def test_code_binding_rejection_does_not_consume(fixture_store,changes):
    make,_,_,_ = fixture_store
    value=code(make())
    with pytest.raises(GrantRejected):
        exchange(make(),value,**changes)
    assert make().verify_access(exchange(make(),value).access_token).identity==ACTOR


def test_refresh_rotation_and_replay_revokes_family(fixture_store):
    make,now,_,_ = fixture_store
    old=exchange(make(),code(make()))
    now[0]+=10
    with pytest.raises(GrantRejected):
        rotate(make(),old.refresh_token,client_id="other")
    new=rotate(make(),old.refresh_token)
    assert new.expires_at == now[0]+60
    with pytest.raises(GrantRejected):
        make().verify_access(old.access_token)
    assert make().verify_access(new.access_token).identity==ACTOR
    with pytest.raises(GrantRejected):
        rotate(make(),old.refresh_token)
    # Replay revocation must survive transaction exit and adapter recreation.
    with pytest.raises(GrantRejected):
        make().verify_access(new.access_token)
    with pytest.raises(GrantRejected):
        rotate(make(),new.refresh_token)


def test_expiry_and_absolute_limit(fixture_store):
    make,now,_,_=fixture_store
    value=code(make())
    now[0]=1030
    with pytest.raises(GrantRejected):
        exchange(make(),value)
    value=code(make())
    pair=exchange(make(),value)
    now[0]=1090
    with pytest.raises(GrantRejected):
        make().verify_access(pair.access_token)
    now[0]=1329
    new=rotate(make(),pair.refresh_token)
    assert new.expires_at==1330
    now[0]=1330
    for invoke in (lambda: make().verify_access(new.access_token),lambda:rotate(make(),new.refresh_token)):
        with pytest.raises(GrantRejected):
            invoke()


@pytest.mark.parametrize("change", ["epoch","role","mfa","disabled","authority_unavailable"])
def test_current_authority_and_disable(fixture_store,change):
    make,_,current,enabled=fixture_store
    value=code(make())
    pair=exchange(make(),code(make()))
    if change=="epoch":
        current[0]=replace(ACTOR,token_epoch=2)
    elif change=="role":
        current[0]=replace(ACTOR,role="OPERATOR")
    elif change=="mfa":
        current[0]=replace(ACTOR,mfa_verified=False)
    elif change=="disabled":
        enabled[0]=False
    store=make()
    if change=="authority_unavailable":
        def unavailable(_):
            raise RuntimeError("fixture authority error")
        store.current_identity=unavailable
    for invoke in (lambda:code(store),lambda:exchange(store,value),
                   lambda:store.verify_access(pair.access_token),lambda:rotate(store,pair.refresh_token)):
        with pytest.raises(GrantRejected):
            invoke()


@pytest.mark.parametrize("kind",["code","refresh"])
def test_concurrent_single_consumer(fixture_store,kind):
    make,_,_,_=fixture_store
    initial=code(make())
    if kind=="refresh":
        initial=exchange(make(),initial).refresh_token
    barrier=Barrier(2)
    def call():
        store=make()
        barrier.wait(timeout=5)
        try:
            return exchange(store,initial) if kind=="code" else rotate(store,initial)
        except GrantRejected:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(call) for _ in range(2)]
        results=[f.result(timeout=15) for f in futures]
    winners=[r for r in results if r is not None]
    assert len(winners)==1
    if kind=="refresh":
        with pytest.raises(GrantRejected):
            make().verify_access(winners[0].access_token)
    else:
        assert make().verify_access(winners[0].access_token).identity==ACTOR


def test_cleanup_retains_replay_history_and_bounds_batch(fixture_store,db_engine):
    make,now,_,_=fixture_store
    old=exchange(make(),code(make()))
    current=rotate(make(),old.refresh_token)
    # A revoked family remains present until its absolute expiry plus
    # retention, not merely the access-token expiry or revocation time.
    with pytest.raises(GrantRejected):
        rotate(make(),old.refresh_token)
    exchange(make(),code(make()))
    exchange(make(),code(make()))
    now[0]=1300
    assert make().prune_expired(retention_seconds=60,batch_size=2)==0
    with db_engine.connect() as conn:
        assert len(conn.execute(select(grants)).all())==3
        assert len(conn.execute(select(proofs)).all())==11
    now[0]=1360
    fresh=exchange(make(),code(make()))
    assert make().prune_expired(retention_seconds=60,batch_size=2)==2
    assert make().prune_expired(retention_seconds=60,batch_size=2)==1
    assert make().prune_expired(retention_seconds=60,batch_size=2)==0
    with db_engine.connect() as conn:
        assert len(conn.execute(select(grants)).all())==1
        assert len(conn.execute(select(proofs)).all())==3
    assert make().verify_access(fresh.access_token).identity==ACTOR
    with pytest.raises(GrantRejected):
        make().verify_access(current.access_token)


def test_cleanup_skips_locked_and_other_resource(fixture_store,db_engine):
    make,now,_,_=fixture_store
    exchange(make(),code(make()))
    other=GrantStore(db_engine,issuer=ISSUER,resource=RESOURCE+"/other",
        lifetime=Lifetime(code=30,access=60,absolute=300),
        current_identity=lambda identity:identity==ACTOR,
        enabled=lambda:True,clock=lambda:now[0])
    code(other,resource=RESOURCE+"/other")
    now[0]=1300
    with db_engine.begin() as conn:
        conn.execute(select(grants.c.id).where(grants.c.resource==RESOURCE).with_for_update()).all()
        assert make().prune_expired(retention_seconds=0,batch_size=100)==0
    assert make().prune_expired(retention_seconds=0,batch_size=100)==1
    assert other.prune_expired(retention_seconds=0,batch_size=100)==1


@pytest.mark.parametrize("retention,batch", [(-1,1),(True,1),(0,0),(0,1001),(0,True)])
def test_cleanup_invalid_bounds(fixture_store,retention,batch):
    make,_,_,_=fixture_store
    with pytest.raises(ValueError):
        make().prune_expired(retention_seconds=retention,batch_size=batch)
