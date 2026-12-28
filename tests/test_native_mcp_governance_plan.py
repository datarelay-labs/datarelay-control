"""Private PostgreSQL tests of existing product governance create workflows."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import select

from app.config import settings
from app.config_concurrency import as_utc
from app.destinations.models import Destination
from app.native_mcp import governance_plan as gp
from app.native_mcp.pipeline_preview import SavedRoutePreviewReference, preview_saved_route
from app.native_mcp.topology_plan import TopologyRejected
from app.native_mcp.transform_plan import persist_transform
from app.protection.models import StreamProtectionRule
from app.routes.models import Route
from tests.test_native_mcp_transform_plan import scenario, snapshot, rows
from tests.test_native_mcp_topology_transaction import fixture_request


@pytest.fixture
def governance_fixture(scenario,monkeypatch):
    factory,draft=scenario
    monkeypatch.setattr(settings,"GDC_PROTECTION_ENABLED",True)
    monkeypatch.setattr(settings,"GDC_CLASSIFICATION_ENABLED",True)
    monkeypatch.setattr(settings,"GDC_SENSITIVE_DETECTION_ENABLED",True)
    mapping={"email":"$.email","event_id":"$.id"}
    second=draft.routes[1].model_copy(update={"mapping":draft.routes[1].mapping.model_copy(
        update={"fields":mapping})})
    draft=draft.model_copy(update={"global_mapping":mapping,"routes":(draft.routes[0],second)})
    tr=persist_transform(factory,draft,request=fixture_request())
    empty=gp.RuleInventory(protection=(),classification=(),policy=())
    global_create=gp.RuleCreates(
        protection=(gp.ProtectionChoice(field_path="$.email",sensitivity_class="pii",protection_mode="full_mask"),),
        classification=(gp.ClassificationChoice(name="global classification",sensitivity_class="pii",
            classification_level="CONFIDENTIAL"),),
        policy=(gp.PolicyChoice(name="global audit",sensitivity_class="pii",action_type="audit_only"),))
    route_create=gp.RuleCreates(
        protection=(gp.ProtectionChoice(field_path="$.email",sensitivity_class="pii",protection_mode="drop_field"),),
        classification=(gp.ClassificationChoice(name="route classification",sensitivity_class="pii",
            classification_level="RESTRICTED"),),
        policy=(gp.PolicyChoice(name="route quarantine",classification_level="RESTRICTED",action_type="quarantine"),))
    gd=gp.GovernanceDraft(reference=draft.reference,stream_id=draft.stream_id,
        stream_updated_at=draft.stream_updated_at,transform=tr.revision,inventory=empty,
        create=global_create,routes=tuple(gp.RouteGovernance(route_id=r.route_id,
            route_updated_at=r.route_updated_at,transform=tr.effective[i].revision,inventory=empty,
            **({"create":route_create,"acknowledge_inherited_replacement":gp.FAMILIES} if i else {}))
            for i,r in enumerate(draft.routes)))
    return factory,gd


def state(db):
    return (snapshot(db),tuple(tuple((r.id,r.updated_at,r.enabled) for r in rows(db,m))
        for m in (*gp.GLOBAL_MODELS,*gp.ROUTE_MODELS)))


def test_atomic_rule_creation_effective_readback_and_pipeline(governance_fixture):
    factory,draft=governance_fixture
    with factory() as db:
        before=state(db)
        plan=gp.prepare_governance(db,draft)
        assert plan.created_rule_count==6
        assert set(plan.inherited_replacements)=={(draft.routes[1].route_id,f) for f in gp.FAMILIES}
        assert state(db)==before
    receipt=gp.persist_governance(factory,draft,request=fixture_request())
    assert receipt.persisted and not receipt.activated and len(receipt.created)==6
    assert {r.family for r in receipt.created}==set(gp.FAMILIES)
    assert [r.protection_status for r in receipt.effective]==["Inherited","Overridden"]
    assert [r.classification_status for r in receipt.effective]==["Inherited","Overridden"]
    assert [r.policy_status for r in receipt.effective]==["Inherited","Overridden"]
    refs=[]
    with factory() as db:
        assert state(db)[0][2]==before[0][2]
        for r in receipt.created:
            model=(gp.GLOBAL_MODELS if r.scope=="stream" else gp.ROUTE_MODELS)[gp.FAMILIES.index(r.family)]
            assert as_utc(db.get(model,r.rule_id).updated_at)==r.revision.updated_at
        for r in draft.routes:
            route=db.get(Route,r.route_id); dest=db.get(Destination,route.destination_id)
            refs.append(SavedRoutePreviewReference(reference=draft.reference,stream_id=draft.stream_id,
                stream_updated_at=draft.stream_updated_at,route_id=r.route_id,
                route_updated_at=as_utc(route.updated_at),destination_id=dest.id,
                destination_updated_at=as_utc(dest.updated_at)))
        assert db.scalar(select(StreamProtectionRule)).source_finding_id is None
        assert db.scalar(select(StreamProtectionRule)).created_by=="fixture-operator"
    sample={"items":[{"event":{"id":"fixture-1","email":"sample@example.invalid"}}]}
    a,b=[preview_saved_route(factory,r,sample).result for r in refs]
    assert a.delivery_allowed and a.preview_messages
    assert a.stage_previews["classification"][0]["classification_level"]=="CONFIDENTIAL"
    assert not b.delivery_allowed and b.preview_messages==[]
    assert b.stage_previews["classification"][0]["classification_level"]=="RESTRICTED"


def test_late_rule_creation_rolls_back(governance_fixture,monkeypatch):
    factory,draft=governance_fixture
    with factory() as db: before=state(db)
    real=gp.create_route_policy_rule
    def fail(*a,**kw):
        real(*a,**kw)
        raise RuntimeError("fixture failure")
    monkeypatch.setattr(gp,"create_route_policy_rule",fail)
    with pytest.raises(TopologyRejected,match="GOVERNANCE_PERSISTENCE_UNCONFIRMED"):
        gp.persist_governance(factory,draft,request=fixture_request())
    with factory() as db: assert state(db)==before


def test_unacknowledged_override_rejected(governance_fixture):
    factory,draft=governance_fixture
    bad=draft.routes[1].model_copy(update={"acknowledge_inherited_replacement":()})
    with pytest.raises(TopologyRejected,match="INHERITED_REPLACEMENT_REVIEW_REQUIRED"):
        gp.persist_governance(factory,draft.model_copy(update={"routes":(draft.routes[0],bad)}),
                              request=fixture_request())


def test_existing_rule_and_stale_inventory_preserved(governance_fixture):
    factory,draft=governance_fixture
    receipt=gp.persist_governance(factory,draft,request=fixture_request())
    with factory() as db: before=state(db)
    with pytest.raises(TopologyRejected,match="GOVERNANCE_REVISION_STALE"):
        gp.persist_governance(factory,draft,request=fixture_request())
    global_refs={r.family:(r.revision,) for r in receipt.created if r.scope=="stream"}
    route_refs={r.family:(r.revision,) for r in receipt.created if r.scope=="route"}
    second=draft.routes[1].model_copy(update={"inventory":gp.RuleInventory(**route_refs)})
    current=draft.model_copy(update={"inventory":gp.RuleInventory(**global_refs),
        "routes":(draft.routes[0],second)})
    with pytest.raises(TopologyRejected,match="EXISTING_RULE_BUNDLE_REVIEW_REQUIRED"):
        gp.persist_governance(factory,current,request=fixture_request())
    with factory() as db: assert state(db)==before


def test_concurrent_empty_rule_set_single_commit(governance_fixture):
    factory,draft=governance_fixture
    barrier=Barrier(2)
    def attempt():
        barrier.wait(timeout=3)
        try:
            return gp.persist_governance(factory,draft,request=fixture_request())
        except TopologyRejected as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(attempt) for _ in range(2)]
        result=[f.result(timeout=12) for f in futures]
    assert sum(isinstance(r,gp.GovernanceReceipt) for r in result)==1
    assert "GOVERNANCE_REVISION_STALE" in result


def test_transform_revision_and_route_inventory_required(governance_fixture):
    factory,draft=governance_fixture
    absent=gp.TransformRevision(mapping=None,enrichment=None)
    with factory() as db:
        with pytest.raises(TopologyRejected):
            gp.prepare_governance(db,draft.model_copy(update={"transform":absent}))
        with pytest.raises(TopologyRejected,match="ROUTE_INVENTORY_CHANGED"):
            gp.prepare_governance(db,draft.model_copy(update={"routes":draft.routes[:1]}))
