"""Private catalog qualification for shared transform authoring stages."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.checkpoints.models import Checkpoint
from app.config_concurrency import as_utc
from app.destinations.models import Destination
from app.enrichments.models import Enrichment
from app.mappings.models import Mapping
from app.native_mcp import transform_plan as tp
from app.native_mcp.topology_plan import TopologyRejected
from app.route_transform.models import RouteMapping, RouteEnrichment
from app.routes.models import Route
from app.runners.route_stage import _apply_route_transform
from app.runners.route_transform_config import resolve_route_transform_config
from app.runtime.route_transform_service import get_route_transform_effective
from app.streams.models import Stream
from tests.test_native_mcp_topology_product_integration import seed, client
from tests.test_native_mcp_topology_transaction import fixture_request, counts


@pytest.fixture
def scenario(db_session):
    reference,dest=seed(db_session)
    dest.enabled=False
    second=Destination(name="second receiver",destination_type="SYSLOG_TCP",
        config_json={"host":"fixture.invalid","port":514},enabled=False)
    stream=Stream(name="fixture",connector_id=reference.connector_id,source_id=reference.source_id,
        stream_type=reference.source_type,config_json={"endpoint":"/events","event_array_path":"$.items",
        "event_root_path":"$.event"},enabled=False,status="STOPPED",polling_interval=60)
    db_session.add_all([second,stream])
    db_session.flush()
    routes=[Route(stream_id=stream.id,destination_id=d.id,enabled=False,status="DISABLED")
            for d in (dest,second)]
    db_session.add_all(routes+[Checkpoint(stream_id=stream.id,checkpoint_type="CUSTOM_FIELD",
        checkpoint_value_json={"cursor":42})])
    db_session.commit()
    absent=tp.TransformRevision(mapping=None,enrichment=None)
    draft=tp.TransformDraft(reference=reference,stream_id=stream.id,stream_updated_at=as_utc(stream.updated_at),
        revision=absent,global_mapping={"event_id":"$.id"},
        global_enrichment=tp.StaticEnrichment(fields={"tag":"global"},override_policy="KEEP_EXISTING"),
        routes=(tp.RouteTransformEdit(route_id=routes[0].id,route_updated_at=as_utc(routes[0].updated_at),
                    revision=absent),
                tp.RouteTransformEdit(route_id=routes[1].id,route_updated_at=as_utc(routes[1].updated_at),
                    revision=absent,mapping=tp.MappingOverride(mode="replace",fields={"message":"$.text"}),
                    enrichment=tp.EnrichmentOverride(mode="replace",config=tp.StaticEnrichment(
                        fields={"tag":"route"},override_policy="KEEP_EXISTING")))))
    factory=sessionmaker(bind=db_session.get_bind(),autoflush=False)
    db_session.rollback()
    return factory,draft


def rows(db,model):
    return db.scalars(select(model).order_by(model.id)).all()


def snapshot(db):
    tables=(Mapping,Enrichment,RouteMapping,RouteEnrichment)
    return (tuple(tuple((r.id,r.updated_at,dict(r.field_mappings_json if hasattr(r,"field_mappings_json")
                else r.enrichment_json)) for r in rows(db,m)) for m in tables),counts(db),
                [(c.checkpoint_value_json,c.updated_at) for c in rows(db,Checkpoint)])


def revision(row):
    return None if row is None else tp.RowRevision(row_id=row.id,updated_at=as_utc(row.updated_at))


def current_draft(db,draft):
    gm=db.scalar(select(Mapping).where(Mapping.stream_id==draft.stream_id))
    ge=db.scalar(select(Enrichment).where(Enrichment.stream_id==draft.stream_id))
    routes=[]
    for choice in draft.routes:
        rm=db.scalar(select(RouteMapping).where(RouteMapping.route_id==choice.route_id))
        re=db.scalar(select(RouteEnrichment).where(RouteEnrichment.route_id==choice.route_id))
        routes.append(choice.model_copy(update={"revision":tp.TransformRevision(mapping=revision(rm),
            enrichment=revision(re)),"mapping":None,"enrichment":None}))
    return draft.model_copy(update={"revision":tp.TransformRevision(mapping=revision(gm),enrichment=revision(ge)),
        "global_mapping":None,"global_unmapped_fields_policy":None,"global_enrichment":None,"routes":tuple(routes)})


def test_atomic_global_route_save_and_actual_transform(scenario,client):
    factory,draft=scenario
    with factory() as db:
        before=snapshot(db)
        plan=tp.prepare_transform(db,draft)
        assert plan.global_payload.mapping.event_array_path=="$.items"
        assert plan.global_payload.mapping.event_root_path=="$.event"
        assert snapshot(db)==before
    receipt=tp.persist_transform(factory,draft,request=fixture_request())
    assert receipt.persisted and not receipt.activated
    assert [x.processing_status for x in receipt.effective]==["Inherited","Overridden"]
    with factory() as db:
        gm,ge=rows(db,Mapping)[0],rows(db,Enrichment)[0]
        rm,re=rows(db,RouteMapping)[0],rows(db,RouteEnrichment)[0]
        assert gm.event_array_path=="$.items" and gm.event_root_path=="$.event"
        assert snapshot(db)[2]==before[2]
        assert not db.get(Stream,draft.stream_id).enabled
        raw=[{"id":"test-id","text":"test-message"}]
        a,b=[_apply_route_transform(stream_id=draft.stream_id,route_id=choice.route_id,
            raw_events=raw,transform_config=resolve_route_transform_config(
                route_mapping=rm if index else None,route_enrichment=re if index else None,
                stream_mapping=gm,stream_enrichment=ge))[0][0]
                for index,choice in enumerate(draft.routes)]
        assert a["event_id"]=="test-id" and a["tag"]=="global"
        assert b["message"]=="test-message" and b["tag"]=="route"
        assert "event_id" not in b and "message" not in a
        assert raw==[{"id":"test-id","text":"test-message"}]
    for index,choice in enumerate(draft.routes):
        read=client.get(f"/api/v1/runtime/routes/{choice.route_id}/transform/effective")
        assert read.status_code==200
        assert read.json()["processing_status"]==receipt.effective[index].processing_status


def test_late_stage_failure_rolls_back(scenario,monkeypatch):
    factory,draft=scenario
    with factory() as db:
        before=snapshot(db)
    real=tp.stage_route_enrichment_ui_config
    def fail(*a,**kw):
        real(*a,**kw)
        raise RuntimeError("fixture failure")
    monkeypatch.setattr(tp,"stage_route_enrichment_ui_config",fail)
    with pytest.raises(TopologyRejected,match="TRANSFORM_PERSISTENCE_UNCONFIRMED"):
        tp.persist_transform(factory,draft,request=fixture_request())
    with factory() as db:
        assert snapshot(db)==before


def test_empty_override_and_explicit_inherit(scenario):
    factory,draft=scenario
    tp.persist_transform(factory,draft,request=fixture_request())
    with factory() as db:
        current=current_draft(db,draft)
    choice=current.routes[1].model_copy(update={"mapping":tp.MappingOverride(mode="replace",fields={}),
        "enrichment":tp.EnrichmentOverride(mode="inherit")})
    empty=current.model_copy(update={"routes":(current.routes[0],choice)})
    receipt=tp.persist_transform(factory,empty,request=fixture_request())
    assert receipt.effective[1].processing_status=="Mixed"
    with factory() as db:
        assert rows(db,RouteMapping)[0].field_mappings_json=={}
        assert rows(db,RouteEnrichment)==[]
        current=current_draft(db,draft)
    choice=current.routes[1].model_copy(update={"mapping":tp.MappingOverride(mode="inherit")})
    receipt=tp.persist_transform(factory,current.model_copy(update={"routes":(current.routes[0],choice)}),
        request=fixture_request())
    assert receipt.effective[1].processing_status=="Inherited"


def test_concurrent_absent_revision_only_one_commit(scenario):
    factory,draft=scenario
    barrier=Barrier(2)
    def attempt():
        barrier.wait(timeout=3)
        try:
            return tp.persist_transform(factory,draft,request=fixture_request())
        except TopologyRejected as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(attempt) for _ in range(2)]
        results=[f.result(timeout=12) for f in futures]
    assert sum(isinstance(r,tp.TransformReceipt) for r in results)==1
    assert "TRANSFORM_REVISION_STALE" in results


@pytest.mark.parametrize("kind",["global","route"])
def test_actual_transform_revision_stale(scenario,kind):
    factory,draft=scenario
    tp.persist_transform(factory,draft,request=fixture_request())
    with factory() as db:
        current=current_draft(db,draft)
    with factory.begin() as db:
        row=rows(db,Mapping if kind=="global" else RouteEnrichment)[0]
        row.updated_at+=timedelta(seconds=1)
    stale=current.model_copy(update={"global_mapping":{"x":"$.id"}})
    with pytest.raises(TopologyRejected,match="TRANSFORM_REVISION_STALE"):
        tp.persist_transform(factory,stale,request=fixture_request())


def test_incomplete_inventory_and_advanced_rejected(scenario):
    factory,draft=scenario
    with factory() as db:
        with pytest.raises(TopologyRejected,match="ROUTE_INVENTORY_CHANGED"):
            tp.prepare_transform(db,draft.model_copy(update={"routes":draft.routes[:1]}))
    tp.persist_transform(factory,draft,request=fixture_request())
    with factory.begin() as db:
        rows(db,Enrichment)[0].enrichment_json={"__rules":[{"type":"fixture"}]}
    with factory() as db:
        current=current_draft(db,draft)
        changed=current.model_copy(update={"global_enrichment":draft.global_enrichment})
        with pytest.raises(TopologyRejected,match="ADVANCED_TRANSFORM_REVIEW_REQUIRED"):
            tp.prepare_transform(db,changed)


def test_invalid_field_and_extraction_path_rejected(scenario):
    factory,draft=scenario
    with factory() as db:
        for fields in ({"mapping_mode":"$.id"},{"id":"$.items.event.id"},{"a..b":"$.id"}):
            bad=draft.model_copy(update={"global_mapping":fields})
            with pytest.raises(TopologyRejected):
                tp.prepare_transform(db,bad)


def test_noop_and_post_commit_row_revisions(scenario):
    factory,draft=scenario
    receipt=tp.persist_transform(factory,draft,request=fixture_request())
    with factory() as db:
        current=current_draft(db,draft)
        assert current.revision==receipt.revision
        assert [r.revision for r in current.routes]==[r.revision for r in receipt.effective]
        before=snapshot(db)
    noop=current.model_copy(update={"global_mapping":draft.global_mapping,
        "global_enrichment":draft.global_enrichment})
    with pytest.raises(TopologyRejected,match="NO_CONFIGURATION_CHANGE"):
        tp.persist_transform(factory,noop,request=fixture_request())
    with factory() as db:
        assert snapshot(db)==before

def test_explicit_unmapped_policy_preserved_and_raw_override(scenario):
    factory,draft=scenario
    raw=tp.MappingOverride(mode="replace",fields={},unmapped_fields_policy="pass_through")
    choice=draft.routes[1].model_copy(update={"mapping":raw,"enrichment":None})
    draft=draft.model_copy(update={"global_unmapped_fields_policy":"drop_unmapped",
        "global_enrichment":None,"routes":(draft.routes[0],choice)})
    with factory() as db:
        before=snapshot(db)
    receipt=tp.persist_transform(factory,draft,request=fixture_request())
    assert [(r.unmapped_fields_policy,r.mapping_count) for r in receipt.effective]==[
        ("drop_unmapped",1),("pass_through",0)]
    with factory() as db:
        gm=rows(db,Mapping)[0]
        rm=rows(db,RouteMapping)[0]
        assert gm.field_mappings_json=={"event_id":"$.id","unmapped_fields_policy":"drop_unmapped"}
        assert rm.field_mappings_json=={"unmapped_fields_policy":"pass_through"}
        assert snapshot(db)[2]==before[2]
        raw_events=[{"id":12,"text":"fixture text","nested":{"value":1}}]
        results=[_apply_route_transform(stream_id=draft.stream_id,route_id=r.route_id,
            raw_events=raw_events,transform_config=resolve_route_transform_config(
                route_mapping=rm if i else None,route_enrichment=None,
                stream_mapping=gm,stream_enrichment=None))[0]
            for i,r in enumerate(draft.routes)]
        assert results==[[{"event_id":12}],raw_events]
        current=current_draft(db,draft)
    changed=current.model_copy(update={"global_mapping":{"id":"$.id"}})
    receipt=tp.persist_transform(factory,changed,request=fixture_request())
    assert receipt.effective[0].unmapped_fields_policy=="drop_unmapped"
    with factory() as db:
        assert rows(db,Mapping)[0].field_mappings_json["unmapped_fields_policy"]=="drop_unmapped"
        current=current_draft(db,draft)
    receipt=tp.persist_transform(factory,current.model_copy(update={"global_unmapped_fields_policy":"pass_through"}),
        request=fixture_request())
    assert receipt.effective[0].unmapped_fields_policy=="pass_through"
    with factory() as db:
        assert rows(db,Mapping)[0].field_mappings_json=={"id":"$.id","unmapped_fields_policy":"pass_through"}


def test_policy_does_not_silently_replace_advanced_rules(scenario):
    factory,draft=scenario
    tp.persist_transform(factory,draft,request=fixture_request())
    with factory.begin() as db:
        rows(db,Mapping)[0].field_mappings_json={"event_id":"$.id","transform_rules":[]}
    with factory() as db:
        current=current_draft(db,draft)
        with pytest.raises(TopologyRejected,match="ADVANCED_TRANSFORM_REVIEW_REQUIRED"):
            tp.prepare_transform(db,current.model_copy(update={"global_unmapped_fields_policy":"drop_unmapped"}))


def test_policy_requires_explicit_valid_mapping():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        tp.MappingOverride(mode="inherit",unmapped_fields_policy="pass_through")
    with pytest.raises(ValidationError):
        tp.MappingOverride(mode="replace",fields={},unmapped_fields_policy="drop_unmapped")
    for value in ("unknown",True,None):
        with pytest.raises(TopologyRejected):
            tp._basic_mapping({"event_id":"$.id","unmapped_fields_policy":value})
    with pytest.raises(TopologyRejected):
        tp._compose_mapping({"unmapped_fields_policy":"$.id"},None,{})
    with pytest.raises(TopologyRejected):
        tp._compose_mapping({},None,{"event_id":"$.id","unmapped_fields_policy":"drop_unmapped"})
