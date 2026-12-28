"""Private PostgreSQL qualification of internal atomic persistence.

The Request principal is fixture-only; this is not an MCP authorization test.
No public write endpoint, external connection, or live worker is involved.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

import pytest
from sqlalchemy import select, func
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from app.audit.models import AuditLog
from app.auth.role_guard import AuthContext
from app.checkpoints.models import Checkpoint
from app.config_concurrency import as_utc
from app.destinations.models import Destination
from app.http.bounded_probe import ApprovedProbeRoute
from app.native_mcp.connector_reference import HttpDiscoveryDraft
from app.native_mcp.discovery_session import fetch_bound_sample
from app.native_mcp.topology_plan import ExistingStream, TopologyDraft, TopologyRejected
from app.native_mcp import topology_transaction as txn
from app.platform_admin.models import PlatformAuditEvent, PlatformConfigVersion
from app.routes.models import Route
from app.sources.models import Source
from app.streams.models import Stream
from app.streams.repository import get_enabled_stream_ids
from tests.test_native_mcp_discovery_analysis import response
from tests.test_native_mcp_topology_plan import new_stream, new_route
from tests.test_native_mcp_topology_product_integration import seed, planned_route, client


def fixture_request():
    request = Request({"type":"http","method":"POST","path":"/fixture","headers":[]})
    request.state.auth = AuthContext(username="fixture-operator",role="OPERATOR",
                                      source="dev_header",user_id=123)
    return request


@pytest.fixture
def scenario(db_session):
    reference, destination = seed(db_session)
    with patch("app.native_mcp.discovery_session.run_http_api_test",return_value=response(
            {"items":[{"id":i,"data":"fixture-only"} for i in range(12)]})):
        sample = fetch_bound_sample(db_session, HttpDiscoveryDraft(reference=reference,endpoint="/events"),
            ApprovedProbeRoute("https://fixture.invalid/events","127.0.0.1"))
    draft = TopologyDraft(reference=reference,stream=new_stream(),
                         routes=(new_route(),planned_route(destination)))
    factory = sessionmaker(bind=db_session.get_bind(),autoflush=False)
    db_session.rollback()
    return factory,draft,sample


def counts(db):
    return {m.__tablename__:db.scalar(select(func.count()).select_from(m))
            for m in (Stream,Destination,Route,Checkpoint,AuditLog,PlatformAuditEvent,PlatformConfigVersion)}


def test_atomic_commit_and_existing_api_readback(scenario,client):
    factory,draft,sample=scenario
    receipt=txn.persist_disabled_topology(factory,draft,request=fixture_request(),sample=sample)
    assert receipt.persisted and not receipt.activated and receipt.stream_created
    assert len(receipt.routes)==2
    assert sum(r.destination_created for r in receipt.routes)==1
    with factory() as db:
        assert counts(db)=={"streams":1,"destinations":2,"routes":2,"checkpoints":0,
            "audit_logs":4,"platform_audit_events":4,"platform_config_versions":4}
        assert db.scalar(select(Stream)).source_id==draft.reference.source_id
        assert receipt.stream_id not in get_enabled_stream_ids(db)
        assert set(db.scalars(select(AuditLog.actor_username)))=={"fixture-operator"}
        assert as_utc(db.get(Stream,receipt.stream_id).updated_at)==receipt.stream_revision
        for r in receipt.routes:
            row=db.get(Route,r.route_id)
            assert row.stream_id==receipt.stream_id and not row.enabled and row.status=="DISABLED"
            assert as_utc(row.updated_at)==r.route_revision
            assert as_utc(db.get(Destination,r.destination_id).updated_at)==r.destination_revision
    stream=client.get(f"/api/v1/streams/{receipt.stream_id}")
    assert stream.status_code==200 and stream.json()["status"]=="STOPPED"
    assert stream.json()["polling_interval"]==60
    for r in receipt.routes:
        read=client.get(f"/api/v1/routes/{r.route_id}")
        assert read.status_code==200 and read.json()["destination_id"]==r.destination_id


def test_failure_after_last_route_and_journal_rolls_back_everything(scenario,monkeypatch):
    factory,draft,sample=scenario
    real=txn.stage_route_create
    calls=[]
    def fail_after_stage(*args,**kwargs):
        row=real(*args,**kwargs)
        calls.append(row.id)
        if len(calls)==2:
            raise RuntimeError("fixture late failure")
        return row
    monkeypatch.setattr(txn,"stage_route_create",fail_after_stage)
    with factory() as db:
        before=counts(db)
    with pytest.raises(TopologyRejected,match="TOPOLOGY_PERSISTENCE_UNCONFIRMED"):
        txn.persist_disabled_topology(factory,draft,request=fixture_request(),sample=sample)
    assert len(calls)==2
    with factory() as db:
        assert counts(db)==before
        assert db.scalar(select(Destination.enabled)) is True


@pytest.mark.parametrize("entity",["source","destination"])
def test_dependency_change_rejects_before_any_write(scenario,entity):
    factory,draft,sample=scenario
    with factory.begin() as db:
        row=(db.get(Source,draft.reference.source_id) if entity=="source"
             else db.get(Destination,draft.routes[1].destination.destination_id))
        row.updated_at=row.updated_at+timedelta(seconds=1)
    with factory() as db:
        before=counts(db)
    with pytest.raises(TopologyRejected):
        txn.persist_disabled_topology(factory,draft,request=fixture_request(),sample=sample)
    with factory() as db:
        assert counts(db)==before


def test_two_concurrent_attempts_do_not_duplicate_collection(scenario):
    factory,draft,sample=scenario
    barrier=Barrier(2)
    def attempt():
        barrier.wait(timeout=3)
        try:
            return txn.persist_disabled_topology(factory,draft,request=fixture_request(),sample=sample)
        except TopologyRejected as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures=[executor.submit(attempt) for _ in range(2)]
        results=[f.result(timeout=12) for f in futures]
    assert sum(isinstance(r,txn.TopologyReceipt) for r in results)==1
    assert "REUSE_EXISTING_STREAM_REQUIRED" in results
    with factory() as db:
        assert counts(db)=={"streams":1,"destinations":2,"routes":2,"checkpoints":0,
            "audit_logs":4,"platform_audit_events":4,"platform_config_versions":4}


def test_reuse_existing_stream_and_preserve_checkpoint(scenario):
    factory,draft,_=scenario
    with factory.begin() as db:
        stream=Stream(name="fixture running stream",connector_id=draft.reference.connector_id,
            source_id=draft.reference.source_id,stream_type=draft.reference.source_type,
            config_json={"endpoint":"/events"},polling_interval=300,enabled=True,status="RUNNING")
        db.add(stream)
        db.flush()
        old=Route(stream_id=stream.id,destination_id=draft.routes[1].destination.destination_id,
            enabled=True,status="ENABLED")
        db.add(old)
        db.flush()
        sid,rid,revision=stream.id,old.id,as_utc(stream.updated_at)
    reuse=TopologyDraft(reference=draft.reference,stream=ExistingStream(stream_id=sid,updated_at=revision),
                        routes=(draft.routes[0],))
    receipt=txn.persist_disabled_topology(factory,reuse,request=fixture_request())
    assert not receipt.stream_created and receipt.stream_revision==revision
    with factory() as db:
        row=db.get(Stream,sid)
        assert row.enabled and row.status=="RUNNING" and row.polling_interval==300
        assert db.get(Route,rid).enabled
        assert len(db.scalars(select(Stream)).all())==1
        assert len(db.scalars(select(Route)).all())==2
        assert db.scalar(select(Checkpoint)) is None
        assert sid in get_enabled_stream_ids(db)


def test_concurrent_product_destination_name_creation(scenario):
    from fastapi import HTTPException
    from app.destinations.schemas import DestinationCreate
    from app.destinations.service import stage_destination_create

    factory,_,_=scenario
    barrier=Barrier(2)
    def attempt(name):
        barrier.wait(timeout=3)
        try:
            with factory.begin() as db:
                row=stage_destination_create(db,DestinationCreate(
                    name=name,destination_type="SYSLOG_TCP",config_json={"host":"fixture.invalid","port":514}),
                    fixture_request())
                result=row.id
            return result
        except HTTPException as exc:
            return exc.detail["error_code"]
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures=[executor.submit(attempt,name) for name in (" New Receiver ","new receiver")]
        results=[f.result(timeout=12) for f in futures]
    assert sum(type(r) is int for r in results)==1
    assert "DESTINATION_NAME_EXISTS" in results
    with factory() as db:
        assert counts(db)=={"streams":0,"destinations":2,"routes":0,"checkpoints":0,
            "audit_logs":1,"platform_audit_events":1,"platform_config_versions":1}


def test_concurrent_existing_endpoint_change_is_revalidated(scenario,monkeypatch):
    from threading import Event
    factory,draft,sample=scenario
    with factory.begin() as db:
        row=Stream(name="other fixture",connector_id=draft.reference.connector_id,
            source_id=draft.reference.source_id,stream_type=draft.reference.source_type,
            config_json={"endpoint":"/other"},polling_interval=60,enabled=False,status="STOPPED")
        db.add(row)
        db.flush()
        sid=row.id
    locked=Event()
    original=txn._lock_dependencies
    def observe_lock(*args,**kwargs):
        locked.set()
        return original(*args,**kwargs)
    monkeypatch.setattr(txn,"_lock_dependencies",observe_lock)
    def attempt():
        try:
            return txn.persist_disabled_topology(factory,draft,request=fixture_request(),sample=sample)
        except TopologyRejected as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=1) as executor:
        with factory.begin() as db:
            existing=db.get(Stream,sid,with_for_update=True)
            existing.config_json={"endpoint":"/events"}
            db.flush()
            pending=executor.submit(attempt)
            assert locked.wait(3)
        assert pending.result(timeout=12)=="REUSE_EXISTING_STREAM_REQUIRED"
    with factory() as db:
        assert counts(db)=={"streams":1,"destinations":1,"routes":0,"checkpoints":0,
            "audit_logs":0,"platform_audit_events":0,"platform_config_versions":0}
