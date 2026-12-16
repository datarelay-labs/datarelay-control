"""Approved client metadata and persisted registration qualification."""
import json
import asyncio
import pytest
from app.native_mcp.client_contract import parse_metadata, is_cimd_id
from app.native_mcp.client_registry import ClientRegistry
from app.native_mcp.admission import AdmissionPolicy
from app.native_mcp import client_registry
from app.native_mcp.grant_store import grant_metadata
from tests.conftest import _guard_destructive_db_ops

ISSUER="https://issuer.fixture.invalid"
RESOURCE="https://control.fixture.invalid/mcp"
CIMD="https://client.fixture.invalid/oauth/client.json"
META={"client_name":"Fixture client","redirect_uris":["https://client.fixture.invalid/cb"],
      "token_endpoint_auth_method":"none","grant_types":["authorization_code","refresh_token"],
      "response_types":["code"],"scope":"control.read"}

def raw(**changes):
    return json.dumps(META|changes).encode()

@pytest.mark.parametrize("changes",[
    {"client_id":"chosen"},{"client_name":""},{"client_name":"x"+" "*128},{"redirect_uris":[]},
    {"redirect_uris":["https://client.fixture.invalid/cb#"]},
    {"redirect_uris":["https://client.fixture.invalid/cb","https://client.fixture.invalid/cb"]},
    {"redirect_uris":["http://client.fixture.invalid/cb"]},
    {"redirect_uris":["https://client.fixture.invalid/cb?code=prior"]},
    {"redirect_uris":[{}]},{"grant_types":["client_credentials"]},
    {"grant_types":["authorization_code","authorization_code"]},
    {"response_types":["token"]},{"scope":"control.write"},
    {"token_endpoint_auth_method":"client_secret_post"},{"client_secret":"not-supported"},
    {"jwks_uri":"https://client.fixture.invalid/jwks"},{"application_type":"unknown"},
])
def test_registration_rejects_unsupported_metadata(changes):
    with pytest.raises(ValueError):
        parse_metadata(raw(**changes),client_id="fixture-assigned",cimd=False)

@pytest.mark.parametrize("document",[b"",b"{}",b"[]",b'{"client_name":"a","client_name":"b"}',b"x"*16385,b"\xff"])
def test_malformed_metadata(document):
    with pytest.raises(ValueError):
        parse_metadata(document,client_id="fixture-assigned",cimd=False)

@pytest.mark.parametrize("identifier",[
    "http://client.fixture.invalid/meta","https://127.0.0.1/meta",
    "https://localhost/meta","https://client.fixture.invalid/",
    "https://user@client.fixture.invalid/meta","https://client.fixture.invalid/meta#x",
    "https://client.fixture.invalid/meta?x=1","https://client.fixture.invalid/\\meta",
])
def test_cimd_identifier_restrictions(identifier):
    assert not is_cimd_id(identifier)
    with pytest.raises(ValueError):
        parse_metadata(raw(client_id=identifier),client_id=identifier,cimd=True)

def test_exact_cimd_id_and_uris():
    value=parse_metadata(raw(client_id=CIMD),client_id=CIMD,cimd=True)
    assert value.client.client_id==CIMD
    assert value.client.redirect_uris==tuple(META["redirect_uris"])
    for document in (raw(),raw(client_id=CIMD.upper()),raw(client_id=CIMD+"/")):
        with pytest.raises(ValueError):
            parse_metadata(document,client_id=CIMD,cimd=True)

@pytest.fixture
def registry(db_engine,test_db_url):
    _guard_destructive_db_ops(test_db_url)
    assert db_engine.url.database=="gdc_pytest"
    grant_metadata.create_all(db_engine)
    approved=[True]
    def make(**overrides):
        return ClientRegistry(db_engine,**(dict(issuer=ISSUER,resource=RESOURCE,
            approve_metadata=lambda metadata:approved[0],
            admission_policy=AdmissionPolicy(60,100,100,100,8,30))|overrides))
    try: yield make,approved
    finally: grant_metadata.drop_all(db_engine)

def test_persistence_and_scope(registry):
    make,_=registry
    first=make().register_public(raw())
    second=make().import_cimd(CIMD,raw(client_id=CIMD))
    assert first.client_id!=second.client_id and first.client_id!="fixture-assigned"
    assert make().lookup(first.client_id)==first and make().lookup(CIMD)==second
    assert make(resource=RESOURCE+"/other").lookup(CIMD) is None
    assert make(issuer=ISSUER+"/other").lookup(CIMD) is None
    with pytest.raises(ValueError):
        make().import_cimd(CIMD,raw(client_id=CIMD,redirect_uris=["https://other.fixture.invalid/cb"]))
    assert make().lookup(CIMD)==second

def test_approval_required(registry):
    make,approved=registry
    approved[0]=False
    with pytest.raises(ValueError):
        make().register_public(raw())
    with pytest.raises(ValueError):
        make().import_cimd(CIMD,raw(client_id=CIMD))
    assert make().lookup(CIMD) is None
    def unavailable(_):
        raise RuntimeError("fixture authority unavailable")
    with pytest.raises(ValueError):
        make(approve_metadata=unavailable).import_cimd(CIMD,raw(client_id=CIMD))

def test_discover_cimd_persistence_and_no_refresh(registry, monkeypatch):
    make, _ = registry
    calls = []

    async def fetch(identifier, *, authenticated):
        calls.append(identifier)
        assert authenticated is True
        return parse_metadata(raw(client_id=identifier), client_id=identifier, cimd=True)

    monkeypatch.setattr(client_registry, "fetch_cimd", fetch)
    client = asyncio.run(make().discover_cimd(CIMD, authorize_retrieval=lambda: True))
    assert make().lookup(CIMD) == client
    with pytest.raises(ValueError, match="already registered"):
        asyncio.run(make().discover_cimd(CIMD, authorize_retrieval=lambda: True))
    assert calls == [CIMD]


@pytest.mark.parametrize("authorized", [lambda: False, lambda: 1, lambda: None])
def test_discover_requires_authority_before_network(registry, monkeypatch, authorized):
    make, _ = registry

    async def fetch(*args, **kwargs):
        pytest.fail("unexpected metadata retrieval")

    monkeypatch.setattr(client_registry, "fetch_cimd", fetch)
    with pytest.raises(ValueError, match="not permitted"):
        asyncio.run(make().discover_cimd(CIMD, authorize_retrieval=authorized))
    assert make().lookup(CIMD) is None


def test_discover_rechecks_authority_after_network(registry, monkeypatch):
    make, _ = registry
    current = [True]

    async def fetch(identifier, *, authenticated):
        current[0] = False
        return parse_metadata(raw(client_id=identifier), client_id=identifier, cimd=True)

    monkeypatch.setattr(client_registry, "fetch_cimd", fetch)
    with pytest.raises(ValueError, match="not permitted"):
        asyncio.run(make().discover_cimd(CIMD, authorize_retrieval=lambda: current[0]))
    assert make().lookup(CIMD) is None


def test_discover_still_requires_registration_approval(registry, monkeypatch):
    make, approved = registry
    approved[0] = False

    async def fetch(identifier, *, authenticated):
        return parse_metadata(raw(client_id=identifier), client_id=identifier, cimd=True)

    monkeypatch.setattr(client_registry, "fetch_cimd", fetch)
    with pytest.raises(ValueError, match="registration not approved"):
        asyncio.run(make().discover_cimd(CIMD, authorize_retrieval=lambda: True))
    assert make().lookup(CIMD) is None


def test_client_revocation_invalidates_all_proofs_and_is_scoped(registry, db_engine):
    from app.native_mcp.grant_store import GrantStore, GrantRejected, Identity, Lifetime, pkce_s256, grants
    from sqlalchemy import select
    make, _ = registry
    first = make().import_cimd(CIMD, raw(client_id=CIMD))
    other = make().register_public(raw())
    cross = make(resource=RESOURCE+"/other").import_cimd(CIMD, raw(client_id=CIMD))
    actor = Identity(7, 1, "VIEWER", True)
    verifier = "a"*43
    def store(resource=RESOURCE):
        return GrantStore(db_engine, issuer=ISSUER, resource=resource,
                          lifetime=Lifetime(30,60,300), current_identity=lambda x: x==actor,
                          enabled=lambda: True)
    def issue(client, resource=RESOURCE):
        redirect = client.redirect_uris[0]
        return store(resource).start_code(identity=actor, client_id=client.client_id,
            redirect_uri=redirect, registered_redirect_uri=redirect, challenge=pkce_s256(verifier),
            resource=resource, consented=True, client_revision=client.revision)
    def exchange(client, code, resource=RESOURCE):
        return store(resource).exchange_code(code, client_id=client.client_id,
            resource=resource, redirect_uri=client.redirect_uris[0], verifier=verifier)
    pending = issue(first)
    tokens = exchange(first, issue(first))
    other_tokens = exchange(other, issue(other))
    cross_tokens = exchange(cross, issue(cross, RESOURCE+"/other"), RESOURCE+"/other")
    with pytest.raises(ValueError, match="not approved"):
        make().revoke_client(CIMD, authorize_revocation=lambda: False)
    assert store().verify_access(tokens.access_token).client_id == CIMD
    assert make().revoke_client(CIMD, authorize_revocation=lambda: True)
    assert not make().revoke_client(CIMD, authorize_revocation=lambda: True)
    assert not make().revoke_client("unknown", authorize_revocation=lambda: True)
    assert make().lookup(CIMD) is None
    for operation in (lambda: issue(first), lambda: exchange(first,pending),
                      lambda: store().verify_access(tokens.access_token),
                      lambda: store().refresh(tokens.refresh_token, client_id=CIMD, resource=RESOURCE)):
        with pytest.raises(GrantRejected):
            operation()
    with pytest.raises(ValueError, match="already registered"):
        make().import_cimd(CIMD, raw(client_id=CIMD))
    assert store().verify_access(other_tokens.access_token).client_id == other.client_id
    assert store(RESOURCE+"/other").verify_access(cross_tokens.access_token).client_id == CIMD
    with db_engine.connect() as conn:
        rows = conn.execute(select(grants).where(grants.c.client_id==CIMD,
                            grants.c.resource==RESOURCE)).all()
        assert len(rows)==2 and all(row.revoked for row in rows)


def test_revoked_client_discovery_does_not_fetch(registry, monkeypatch):
    make, _ = registry
    make().import_cimd(CIMD, raw(client_id=CIMD))
    assert make().revoke_client(CIMD, authorize_revocation=lambda: True)
    async def fetch(*args, **kwargs):
        pytest.fail("revoked client must not be fetched")
    monkeypatch.setattr(client_registry, "fetch_cimd", fetch)
    with pytest.raises(ValueError, match="already registered"):
        asyncio.run(make().discover_cimd(CIMD, authorize_retrieval=lambda: True))


@pytest.mark.parametrize("operation", ["issue","exchange","refresh","verify"])
def test_concurrent_revocation_and_grant_operation(registry, db_engine, operation):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.native_mcp.grant_store import GrantStore, GrantRejected, Identity, Lifetime, pkce_s256
    make, _ = registry
    client=make().import_cimd(CIMD, raw(client_id=CIMD))
    actor=Identity(7,1,"VIEWER",True)
    verifier="a"*43
    redirect=client.redirect_uris[0]
    def store():
        return GrantStore(db_engine, issuer=ISSUER, resource=RESOURCE,
            lifetime=Lifetime(30,60,300), current_identity=lambda x:x==actor, enabled=lambda:True)
    def issue():
        return store().start_code(identity=actor, client_id=CIMD, redirect_uri=redirect,
            registered_redirect_uri=redirect, challenge=pkce_s256(verifier),
            resource=RESOURCE, consented=True, client_revision=client.revision)
    def exchange(value):
        return store().exchange_code(value, client_id=CIMD, resource=RESOURCE,
                                    redirect_uri=redirect, verifier=verifier)
    pending=issue()
    tokens=exchange(issue())
    barrier=Barrier(2)
    def grant_operation():
        barrier.wait(timeout=5)
        try:
            return {"issue":issue, "exchange":lambda:exchange(pending),
                    "refresh":lambda:store().refresh(tokens.refresh_token,client_id=CIMD,resource=RESOURCE),
                    "verify":lambda:store().verify_access(tokens.access_token)}[operation]()
        except GrantRejected:
            return None
    def revoke():
        barrier.wait(timeout=5)
        return make().revoke_client(CIMD, authorize_revocation=lambda:True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        action=pool.submit(grant_operation)
        revoked=pool.submit(revoke)
        result=action.result(timeout=15)
        assert revoked.result(timeout=15)
    for invoke in (issue, lambda:exchange(pending),lambda:store().verify_access(tokens.access_token),
                   lambda:store().refresh(tokens.refresh_token,client_id=CIMD,resource=RESOURCE)):
        with pytest.raises(GrantRejected):
            invoke()
    if operation=="issue" and result:
        with pytest.raises(GrantRejected):
            exchange(result)
    if operation in ("exchange","refresh") and result:
        with pytest.raises(GrantRejected):
            store().verify_access(result.access_token)
        with pytest.raises(GrantRejected):
            store().refresh(result.refresh_token,client_id=CIMD,resource=RESOURCE)


def test_refresh_cimd_revision_and_grant_binding(registry, db_engine, monkeypatch):
    from app.native_mcp.grant_store import GrantStore, GrantRejected, Identity, Lifetime, pkce_s256
    make, _ = registry
    original = make().import_cimd(CIMD, raw(client_id=CIMD))
    assert original.revision == 1
    actor = Identity(7,1,"VIEWER",True)
    verifier = "a"*43
    store = GrantStore(db_engine, issuer=ISSUER, resource=RESOURCE,
        lifetime=Lifetime(30,60,300), current_identity=lambda x:x==actor, enabled=lambda:True)
    def issue(client, redirect=None):
        redirect = redirect or client.redirect_uris[0]
        return store.start_code(identity=actor, client_id=CIMD, redirect_uri=redirect,
            registered_redirect_uri=redirect, challenge=pkce_s256(verifier),
            resource=RESOURCE, consented=True, client_revision=client.revision)
    def exchange(code, client):
        return store.exchange_code(code, client_id=CIMD, resource=RESOURCE,
            redirect_uri=client.redirect_uris[0], verifier=verifier)
    pending=issue(original)
    tokens=exchange(issue(original),original)
    new_uri="https://client.fixture.invalid/new"
    async def fetch(identifier, *, authenticated):
        return parse_metadata(raw(client_id=identifier,redirect_uris=[new_uri]),client_id=identifier,cimd=True)
    monkeypatch.setattr(client_registry,"fetch_cimd",fetch)
    with pytest.raises(ValueError,match="change not approved"):
        asyncio.run(make().refresh_cimd(CIMD,authorize_retrieval=lambda:True,approve_change=lambda old,new:False))
    assert make().lookup(CIMD)==original
    assert store.verify_access(tokens.access_token).client_id==CIMD
    seen=[]
    def approve(old,new):
        seen.append((old.client, new.client))
        return old.client==original and new.client.redirect_uris==(new_uri,)
    refreshed=asyncio.run(make().refresh_cimd(CIMD,authorize_retrieval=lambda:True,approve_change=approve))
    assert len(seen)==1 and refreshed.revision==2 and make().lookup(CIMD)==refreshed
    for operation in (lambda:issue(original),lambda:issue(refreshed,original.redirect_uris[0]),
                      lambda:exchange(pending,original),lambda:store.verify_access(tokens.access_token),
                      lambda:store.refresh(tokens.refresh_token,client_id=CIMD,resource=RESOURCE)):
        with pytest.raises(GrantRejected):
            operation()
    assert store.verify_access(exchange(issue(refreshed),refreshed).access_token).client_id==CIMD


def test_refresh_cimd_unchanged_does_not_revise(registry, monkeypatch):
    make,_=registry
    uris=["https://client.fixture.invalid/a","https://client.fixture.invalid/b"]
    first=make().import_cimd(CIMD,raw(client_id=CIMD,redirect_uris=uris))
    async def fetch(identifier,*,authenticated):
        return parse_metadata(raw(client_id=identifier,redirect_uris=list(reversed(uris))),
                              client_id=identifier,cimd=True)
    monkeypatch.setattr(client_registry,"fetch_cimd",fetch)
    def approve(*args):
        pytest.fail("unchanged profile does not need change approval")
    assert asyncio.run(make().refresh_cimd(CIMD,authorize_retrieval=lambda:True,approve_change=approve))==first
    assert make().lookup(CIMD)==first


@pytest.mark.parametrize("condition",["lost_authority","revoked","registration_denied"])
def test_refresh_cimd_fails_closed(registry,monkeypatch,condition):
    make,approved=registry
    original=make().import_cimd(CIMD,raw(client_id=CIMD))
    current=[True]
    async def fetch(identifier,*,authenticated):
        if condition=="lost_authority":
            current[0]=False
        elif condition=="revoked":
            make().revoke_client(CIMD,authorize_revocation=lambda:True)
        else:
            approved[0]=False
        return parse_metadata(raw(client_id=identifier,client_name="Changed"),client_id=identifier,cimd=True)
    monkeypatch.setattr(client_registry,"fetch_cimd",fetch)
    with pytest.raises(ValueError):
        asyncio.run(make().refresh_cimd(CIMD,authorize_retrieval=lambda:current[0],approve_change=lambda a,b:True))
    assert make().lookup(CIMD)==(None if condition=="revoked" else original)


def test_refresh_concurrent_review_only_one_winner(registry,monkeypatch):
    from threading import Barrier
    make,_=registry
    make().import_cimd(CIMD,raw(client_id=CIMD))
    barrier=Barrier(2)
    async def fetch(identifier,*,authenticated):
        return parse_metadata(raw(client_id=identifier,client_name="Changed"),client_id=identifier,cimd=True)
    monkeypatch.setattr(client_registry,"fetch_cimd",fetch)
    def approve(old,new):
        barrier.wait(timeout=5)
        return True
    async def call():
        try:
            return await make().refresh_cimd(CIMD,authorize_retrieval=lambda:True,approve_change=approve)
        except ValueError as e:
            assert str(e)=="metadata revision changed"
            return None
    async def scenario():
        return await asyncio.gather(call(),call())
    results=asyncio.run(scenario())
    assert results.count(None)==1
    assert make().lookup(CIMD).revision==2


def test_refresh_unknown_or_revoked_never_fetches(registry,monkeypatch):
    make,_=registry
    async def fetch(*args,**kwargs):
        pytest.fail("inactive client must not be fetched")
    monkeypatch.setattr(client_registry,"fetch_cimd",fetch)
    with pytest.raises(ValueError,match="not active"):
        asyncio.run(make().refresh_cimd(CIMD,authorize_retrieval=lambda:True,approve_change=lambda a,b:True))
    make().import_cimd(CIMD,raw(client_id=CIMD))
    make().revoke_client(CIMD,authorize_revocation=lambda:True)
    with pytest.raises(ValueError,match="not active"):
        asyncio.run(make().refresh_cimd(CIMD,authorize_retrieval=lambda:True,approve_change=lambda a,b:True))


def test_admission_rate_persistent_and_failed_attempt_charged(registry, db_engine):
    from app.native_mcp.admission import AdmissionRejected, admissions
    from sqlalchemy import update
    make, _ = registry
    policy = AdmissionPolicy(60,2,10,10,2,30)
    def instance():
        return make(admission_policy=policy)
    with pytest.raises(ValueError):
        instance().register_public(b"not JSON")
    first = instance().register_public(raw())
    with pytest.raises(AdmissionRejected):
        instance().register_public(raw())
    assert instance().lookup(first.client_id)==first
    with db_engine.begin() as conn:
        conn.execute(update(admissions).values(window_start=admissions.c.window_start-60))
    assert instance().register_public(raw()).client_id!=first.client_id


def test_admission_capacity_serialized_and_revoked_counts(registry):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app.native_mcp.admission import AdmissionRejected
    make,_=registry
    policy=AdmissionPolicy(60,10,10,1,2,30)
    barrier=Barrier(2)
    def instance():
        return make(admission_policy=policy)
    def register():
        barrier.wait(timeout=5)
        try:
            return instance().register_public(raw())
        except AdmissionRejected:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(register) for _ in range(2)]
        results=[f.result(timeout=15) for f in futures]
    assert results.count(None)==1
    winner=next(x for x in results if x is not None)
    assert instance().revoke_client(winner.client_id,authorize_revocation=lambda:True)
    with pytest.raises(AdmissionRejected):
        instance().register_public(raw())
    assert make(resource=RESOURCE+"/other",admission_policy=policy).register_public(raw())


def test_admission_retrieval_scope_concurrency_and_rate(registry,monkeypatch):
    from app.native_mcp.admission import AdmissionRejected
    make,_=registry
    policy=AdmissionPolicy(60,10,2,10,1,30)
    calls=[]
    entered=None
    release=None
    async def fetch(identifier,*,authenticated):
        calls.append(identifier)
        if len(calls)==1:
            entered.set()
            await release.wait()
        return parse_metadata(raw(client_id=identifier),client_id=identifier,cimd=True)
    monkeypatch.setattr(client_registry,"fetch_cimd",fetch)
    def discover(identifier):
        return make(admission_policy=policy).discover_cimd(identifier,authorize_retrieval=lambda:True)
    async def scenario():
        nonlocal entered,release
        entered,release=asyncio.Event(),asyncio.Event()
        pending=asyncio.create_task(discover(CIMD))
        try:
            await asyncio.wait_for(entered.wait(),5)
            with pytest.raises(AdmissionRejected):
                await discover(CIMD+"2")
        finally:
            release.set()
            await pending
        assert (await discover(CIMD+"2")).client_id==CIMD+"2"
        with pytest.raises(AdmissionRejected):
            await discover(CIMD+"3")
    asyncio.run(scenario())
    assert calls==[CIMD,CIMD+"2"]


def test_admission_failed_fetch_lease_expiry_and_recovery(registry,db_engine,monkeypatch):
    from app.native_mcp.admission import AdmissionRejected, admissions
    from sqlalchemy import update
    make,_=registry
    policy=AdmissionPolicy(60,10,10,10,1,30)
    calls=[]
    async def fetch(identifier,*,authenticated):
        calls.append(identifier)
        if len(calls)==1:
            raise ValueError("fixture retrieval failed")
        return parse_metadata(raw(client_id=identifier),client_id=identifier,cimd=True)
    monkeypatch.setattr(client_registry,"fetch_cimd",fetch)
    def discover(identifier):
        return asyncio.run(make(admission_policy=policy).discover_cimd(identifier,authorize_retrieval=lambda:True))
    with pytest.raises(ValueError,match="fixture retrieval failed"):
        discover(CIMD)
    with pytest.raises(AdmissionRejected):
        discover(CIMD)
    # Simulate clock advancing past the abandoned slot without waiting.
    from sqlalchemy import select
    with db_engine.begin() as conn:
        leases=conn.execute(select(admissions.c.leases)).scalar_one()
        assert len(leases)==1
        conn.execute(update(admissions).values(leases={key:0 for key in leases}))
    assert discover(CIMD).client_id==CIMD
    assert calls==[CIMD,CIMD]


def test_admission_policy_mismatch_fails_closed(registry):
    make,_=registry
    make(admission_policy=AdmissionPolicy(60,10,10,10,1,30)).register_public(raw())
    with pytest.raises(ValueError,match="policy mismatch"):
        make(admission_policy=AdmissionPolicy(60,11,10,10,1,30)).register_public(raw())


def test_client_lock_wait_bounded(registry,db_engine):
    import time
    from sqlalchemy.exc import OperationalError
    from app.native_mcp.grant_store import lock_client
    make,_=registry
    first=make().import_cimd(CIMD,raw(client_id=CIMD))
    with db_engine.begin() as conn:
        lock_client(conn,ISSUER,RESOURCE,CIMD,exclusive=True)
        start=time.monotonic()
        with pytest.raises(OperationalError) as exc:
            make().lookup(CIMD)
        assert exc.value.orig.pgcode=="55P03"
        assert 1.5 <= time.monotonic()-start < 6
    assert make().lookup(CIMD)==first


@pytest.mark.parametrize("values",[(0,10,10,10,1,30),(60,True,10,10,1,30),
    (60,10,10,10,65,30),(60,10,10,10,1,5)])
def test_invalid_admission_policy(values):
    with pytest.raises(ValueError):
        AdmissionPolicy(*values)
