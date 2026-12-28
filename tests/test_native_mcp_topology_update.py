"""Private PostgreSQL qualification; no public grant or live worker."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.audit.models import AuditLog
from app.checkpoints.models import Checkpoint
from app.config_concurrency import as_utc
from app.destinations.models import Destination
from app.native_mcp import topology_update as update
from app.native_mcp.topology_plan import TopologyRejected
from app.platform_admin.models import PlatformConfigVersion
from app.routes.models import Route
from app.streams.models import Stream
from tests.test_native_mcp_topology_product_integration import seed, client
from tests.test_native_mcp_topology_transaction import fixture_request, counts


@pytest.fixture
def edit_scenario(db_session):
    reference,dest=seed(db_session)
    dest.enabled=False
    stream=Stream(name="old stream",connector_id=reference.connector_id,
        source_id=reference.source_id,stream_type=reference.source_type,
        config_json={"endpoint":"/events","method":"GET"},polling_interval=60,
        enabled=False,status="STOPPED")
    db_session.add(stream)
    db_session.flush()
    route=Route(stream_id=stream.id,destination_id=dest.id,name="old route",
        enabled=False,status="DISABLED",failure_policy="LOG_AND_CONTINUE")
    checkpoint=Checkpoint(stream_id=stream.id,checkpoint_type="CUSTOM_FIELD",
                          checkpoint_value_json={"cursor":7})
    db_session.add_all([route,checkpoint])
    db_session.commit()
    draft=update.TopologyUpdateDraft(reference=reference,
        stream=update.StreamEdit(stream_id=stream.id,updated_at=as_utc(stream.updated_at),
                                 name="new stream",polling_interval=300),
        routes=(update.RouteEdit(route_id=route.id,updated_at=as_utc(route.updated_at),
            destination_id=dest.id,destination_updated_at=as_utc(dest.updated_at),
            name="new route",failure_policy="RETRY_AND_BACKOFF",destination_name="new receiver"),))
    factory=sessionmaker(bind=db_session.get_bind(),autoflush=False)
    db_session.rollback()
    return factory,draft


def snapshot(db,draft):
    s=db.get(Stream,draft.stream.stream_id)
    r=db.get(Route,draft.routes[0].route_id)
    d=db.get(Destination,draft.routes[0].destination_id)
    c=db.scalar(select(Checkpoint).where(Checkpoint.stream_id==s.id))
    return (s.name,s.polling_interval,s.config_json,s.status,s.enabled,s.updated_at,
        r.name,r.failure_policy,r.status,r.enabled,r.updated_at,d.name,d.enabled,
        d.config_json,d.updated_at,c.checkpoint_value_json,c.updated_at,counts(db))


def test_prepare_read_only_and_atomic_update_readback(edit_scenario,client):
    factory,draft=edit_scenario
    with factory() as db:
        before=snapshot(db,draft)
        plan=update.prepare_topology_update(db,draft)
        assert plan.stream.model_dump(exclude_unset=True)=={
            "expected_updated_at":draft.stream.updated_at,"name":"new stream","polling_interval":300}
        assert plan.routes[0].destination.model_fields_set=={"name","expected_updated_at"}
        assert snapshot(db,draft)==before
    receipt=update.persist_topology_update(factory,draft,request=fixture_request())
    assert receipt.persisted and not receipt.activated
    assert {r.entity_type:r.fields for r in receipt.changes}=={
        "STREAM":("name","polling_interval"),"DESTINATION":("name",),
        "ROUTE":("failure_policy","name")}
    with factory() as db:
        after=snapshot(db,draft)
        assert after[:2]==("new stream",300)
        assert after[2:5]==before[2:5] and after[5]>before[5]
        assert after[6:8]==("new route","RETRY_AND_BACKOFF")
        assert after[8:10]==before[8:10] and after[10]>before[10]
        assert after[11]=="new receiver" and after[12:14]==before[12:14]
        assert after[14]>before[14] and after[15:17]==before[15:17]
        assert after[-1]=={**before[-1],"audit_logs":3,"platform_audit_events":3,
                          "platform_config_versions":3}
        assert set(db.scalars(select(AuditLog.actor_username)))=={"fixture-operator"}
        assert len(db.scalars(select(PlatformConfigVersion)).all())==3
        for entity in receipt.changes:
            assert entity.updated_at==as_utc(db.get({"STREAM":Stream,"ROUTE":Route,
                "DESTINATION":Destination}[entity.entity_type],entity.entity_id).updated_at)
    assert client.get(f"/api/v1/streams/{draft.stream.stream_id}").json()["polling_interval"]==300
    assert client.get(f"/api/v1/routes/{draft.routes[0].route_id}").json()["failure_policy"]=="RETRY_AND_BACKOFF"
    dest_read=client.get(f"/api/v1/destinations/{draft.routes[0].destination_id}").json()
    assert dest_read["name"]=="new receiver" and "fixture-only" not in str(dest_read)


def test_late_failure_rolls_back_updates_and_journals(edit_scenario,monkeypatch):
    factory,draft=edit_scenario
    real=update.stage_route_update
    called=[]
    def fail_after_stage(*args,**kwargs):
        called.append(real(*args,**kwargs).id)
        raise RuntimeError("fixture late failure")
    monkeypatch.setattr(update,"stage_route_update",fail_after_stage)
    with factory() as db:
        before=snapshot(db,draft)
    with pytest.raises(TopologyRejected,match="TOPOLOGY_UPDATE_UNCONFIRMED"):
        update.persist_topology_update(factory,draft,request=fixture_request())
    assert called
    with factory() as db:
        assert snapshot(db,draft)==before


@pytest.mark.parametrize("entity",["stream","route","destination"])
def test_stale_revision_rejected(edit_scenario,entity):
    factory,draft=edit_scenario
    with factory.begin() as db:
        row=db.get({"stream":Stream,"route":Route,"destination":Destination}[entity],
            {"stream":draft.stream.stream_id,"route":draft.routes[0].route_id,
             "destination":draft.routes[0].destination_id}[entity])
        row.updated_at+=timedelta(seconds=1)
    with factory() as db:
        before=snapshot(db,draft)
    with pytest.raises(TopologyRejected):
        update.persist_topology_update(factory,draft,request=fixture_request())
    with factory() as db:
        assert snapshot(db,draft)==before


@pytest.mark.parametrize("entity,code",[
    ("stream","STOPPED_STREAM_REQUIRED"),("route","DISABLED_ROUTE_REQUIRED"),
    ("destination","DISABLED_DESTINATION_REQUIRED")])
def test_active_objects_rejected(edit_scenario,entity,code):
    factory,draft=edit_scenario
    with factory.begin() as db:
        row=db.get({"stream":Stream,"route":Route,"destination":Destination}[entity],
            {"stream":draft.stream.stream_id,"route":draft.routes[0].route_id,
             "destination":draft.routes[0].destination_id}[entity])
        row.enabled=True
        db.flush()
        rev=as_utc(row.updated_at)
    if entity=="stream":
        draft=draft.model_copy(update={"stream":draft.stream.model_copy(update={"updated_at":rev})})
    else:
        field="updated_at" if entity=="route" else "destination_updated_at"
        draft=draft.model_copy(update={"routes":(draft.routes[0].model_copy(update={field:rev}),)})
    with pytest.raises(TopologyRejected,match=code):
        update.persist_topology_update(factory,draft,request=fixture_request())


def test_shared_destination_rename_rejected(edit_scenario):
    factory,draft=edit_scenario
    with factory.begin() as db:
        s=Stream(name="other",connector_id=draft.reference.connector_id,
                 source_id=draft.reference.source_id,stream_type=draft.reference.source_type)
        db.add(s)
        db.flush()
        db.add(Route(stream_id=s.id,destination_id=draft.routes[0].destination_id))
    with pytest.raises(TopologyRejected,match="DESTINATION_SHARED_OR_REFERENCED"):
        update.persist_topology_update(factory,draft,request=fixture_request())


def test_concurrent_same_revision_exactly_one_update(edit_scenario):
    factory,draft=edit_scenario
    barrier=Barrier(2)
    def attempt():
        barrier.wait(timeout=3)
        try:
            return update.persist_topology_update(factory,draft,request=fixture_request())
        except TopologyRejected as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures=[executor.submit(attempt) for _ in range(2)]
        results=[f.result(timeout=12) for f in futures]
    assert sum(isinstance(r,update.TopologyUpdateReceipt) for r in results)==1
    assert "TOPOLOGY_INVALID_OR_STALE" in results
    with factory() as db:
        assert counts(db)["platform_config_versions"]==3


def test_strict_restricted_schema_and_noop(edit_scenario):
    factory,draft=edit_scenario
    raw=draft.model_dump()
    raw["stream"]["enabled"]=True
    with pytest.raises(ValueError):
        update.TopologyUpdateDraft.model_validate(raw)
    raw=draft.model_dump()
    raw["routes"][0]["config_json"]={"url":"https://fixture.invalid"}
    with pytest.raises(ValueError):
        update.TopologyUpdateDraft.model_validate(raw)
    noop=update.TopologyUpdateDraft(reference=draft.reference,
        stream=draft.stream.model_copy(update={"name":"old stream","polling_interval":60}))
    with factory() as db:
        with pytest.raises(TopologyRejected,match="NO_CONFIGURATION_CHANGE"):
            update.prepare_topology_update(db,noop)


def test_runtime_owner_rejected(edit_scenario,monkeypatch):
    factory,draft=edit_scenario
    monkeypatch.setattr(update,"is_stream_runtime_active",lambda **kw: True)
    with pytest.raises(TopologyRejected,match="STREAM_RUNTIME_OWNER_ACTIVE"):
        update.persist_topology_update(factory,draft,request=fixture_request())

def test_reviewed_exclusive_destination_enable_keeps_route_and_stream_stopped(edit_scenario):
    factory, original = edit_scenario
    target = original.routes[0].model_copy(update={
        "name":None,"failure_policy":None,"destination_name":None,"destination_enabled":True})
    draft = update.TopologyUpdateDraft(reference=original.reference,
        stream=original.stream.model_copy(update={"name":None,"polling_interval":None}),routes=(target,))
    request = fixture_request()
    review = update.review_topology_update(factory,draft,request=request)
    assert len(review.changes)==1 and review.changes[0].field=="enabled"
    assert review.changes[0].before is False and review.changes[0].after is True
    with pytest.raises(TopologyRejected,match="DESTINATION_ENABLE_REVIEW_REQUIRED"):
        update.persist_topology_update(factory,draft,request=request)
    with factory() as db:
        before=snapshot(db,draft)
    receipt=update.apply_reviewed_topology_update(factory,draft,request=request,review=review)
    assert receipt.persisted and not receipt.activated and receipt.changes[0].fields==("enabled",)
    with factory() as db:
        after=snapshot(db,draft)
        assert after[3:5]==before[3:5] and after[8:10]==before[8:10]
        assert after[12] is True and after[15:17]==before[15:17]
    with pytest.raises(TopologyRejected):
        update.apply_reviewed_topology_update(factory,draft,request=request,review=review)


def test_destination_enable_shared_target_rejected(edit_scenario):
    factory, original = edit_scenario
    target = original.routes[0].model_copy(update={
        "name":None,"failure_policy":None,"destination_name":None,"destination_enabled":True})
    draft = update.TopologyUpdateDraft(reference=original.reference,
        stream=original.stream.model_copy(update={"name":None,"polling_interval":None}),routes=(target,))
    with factory.begin() as db:
        s=Stream(name="other stream",connector_id=draft.reference.connector_id,
            source_id=draft.reference.source_id,enabled=False,status="STOPPED")
        db.add(s)
        db.flush()
        db.add(Route(stream_id=s.id,destination_id=target.destination_id,enabled=False,status="DISABLED"))
    with pytest.raises(TopologyRejected,match="DESTINATION_SHARED_OR_REFERENCED"):
        update.review_topology_update(factory,draft,request=fixture_request())
