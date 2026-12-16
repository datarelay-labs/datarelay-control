"""Actual native route preview against a private PostgreSQL fixture."""
from datetime import timedelta

import pytest
from sqlalchemy import select, func

from app.config import settings
from app.config_concurrency import as_utc
from app.destinations.models import Destination
from app.native_mcp.pipeline_preview import SavedRoutePreviewReference, preview_saved_route
from app.native_mcp.topology_plan import TopologyRejected
from app.native_mcp.transform_plan import persist_transform
from app.protection.models import StreamProtectionRule, StreamPolicyRule, IdentityVaultEntry
from app.classification.models import StreamClassificationRule
from app.route_protection.operator_workflow import create_route_protection_rule
from app.route_classification.operator_workflow import create_route_classification_rule
from app.route_policy.operator_workflow import create_route_policy_rule
from app.quarantine.models import StreamQuarantineEvent
from app.routes.models import Route
from app.streams.models import Stream
from app.runners.stream_loader import load_stream_context
from app.runtime.preview_service import run_route_delivery_preview, PreviewRequestError
from app.runtime.schemas import RouteDeliveryPreviewRequest
from app.logs.models import DeliveryLog
from tests.test_native_mcp_transform_plan import scenario, snapshot
from tests.test_native_mcp_topology_transaction import fixture_request


@pytest.fixture
def preview_fixture(scenario, monkeypatch):
    factory,draft=scenario
    monkeypatch.setattr(settings,"GDC_PROTECTION_ENABLED",True)
    monkeypatch.setattr(settings,"GDC_CLASSIFICATION_ENABLED",True)
    monkeypatch.setattr(settings,"GDC_SENSITIVE_DETECTION_ENABLED",True)
    # Map email for both routes; use ordinary fixture data.
    mapping={"email":"$.email","event_id":"$.id"}
    second=draft.routes[1].model_copy(update={"mapping":draft.routes[1].mapping.model_copy(
        update={"fields":mapping})})
    draft=draft.model_copy(update={"global_mapping":mapping,"routes":(draft.routes[0],second)})
    persist_transform(factory,draft,request=fixture_request())
    refs=[]
    with factory.begin() as db:
        db.add_all([
            StreamProtectionRule(stream_id=draft.stream_id,field_path="$.email",
                sensitivity_class="pii",protection_mode="full_mask",enabled=True,created_by="fixture"),
            StreamClassificationRule(stream_id=draft.stream_id,name="global classification",enabled=True,
                condition_json={"sensitivity_class":"pii"},classification_level="CONFIDENTIAL"),
            StreamPolicyRule(stream_id=draft.stream_id,name="global audit",enabled=True,
                condition_json={"sensitivity_class":"pii"},action_type="audit_only"),
        ])
        for index,choice in enumerate(draft.routes):
            route=db.get(Route,choice.route_id)
            dest=db.get(Destination,route.destination_id)
            if index:
                create_route_protection_rule(db,route_id=route.id,field_path="$.email",
                    sensitivity_class="pii",protection_mode="drop_field",enabled=True,
                    actor_username="fixture")
                create_route_classification_rule(db,route_id=route.id,name="route classification",
                    enabled=True,condition_json={"sensitivity_class":"pii"},classification_level="RESTRICTED")
                create_route_policy_rule(db,route_id=route.id,name="route quarantine",enabled=True,
                    condition_json={"classification_level":"RESTRICTED"},action_type="quarantine")
            refs.append(SavedRoutePreviewReference(reference=draft.reference,stream_id=draft.stream_id,
                stream_updated_at=draft.stream_updated_at,route_id=route.id,
                route_updated_at=as_utc(route.updated_at),destination_id=dest.id,
                destination_updated_at=as_utc(dest.updated_at)))
    return factory,refs


def state(db):
    return (snapshot(db),tuple(db.scalar(select(func.count()).select_from(m)) for m in
        (IdentityVaultEntry,StreamQuarantineEvent,DeliveryLog)),
        [(r.id,r.enabled,r.status,r.updated_at) for r in db.scalars(select(Route).order_by(Route.id))],
        [(d.id,d.enabled,d.updated_at) for d in db.scalars(select(Destination).order_by(Destination.id))])


def sample():
    return {"items":[{"event":{"id":"fixture-1","email":"sample@example.invalid"}}]}


def test_disabled_routes_actual_governance_pipeline(preview_fixture):
    factory,refs=preview_fixture
    with factory() as db:
        before=state(db)
    first=preview_saved_route(factory,refs[0],sample())
    second=preview_saved_route(factory,refs[1],sample())
    for evidence in (first,second):
        assert not evidence.route_enabled and not evidence.destination_enabled
        assert not evidence.persisted and not evidence.delivery_performed and not evidence.checkpoint_advanced
        assert evidence.result.preview_event_count==1
        stages=evidence.result.stage_previews
        assert {"input","mapping","transform","protection","classification","policy","destination"} <= set(stages)
        assert evidence.result.route_id in [r.route_id for r in refs]
    assert first.result.stage_previews["protection"][0]["email"]!="sample@example.invalid"
    assert first.result.stage_previews["classification"][0]["classification_level"]=="CONFIDENTIAL"
    assert first.result.delivery_allowed and first.result.preview_messages
    assert "email" not in second.result.stage_previews["protection"][0]
    assert second.result.stage_previews["classification"][0]["classification_level"]=="RESTRICTED"
    assert not second.result.delivery_allowed and second.result.preview_messages==[]
    assert second.result.policy_action=="quarantine"
    with factory() as db:
        assert state(db)==before


def test_existing_runtime_and_public_formatter_gates_unchanged(preview_fixture):
    factory,refs=preview_fixture
    ref=refs[0]
    with factory() as db:
        with pytest.raises(ValueError,match="no enabled routes"):
            load_stream_context(db,ref.stream_id,require_enabled_stream=False)
        with pytest.raises(ValueError):
            load_stream_context(db,ref.stream_id,preview_route_id=ref.route_id)
        ctx=load_stream_context(db,ref.stream_id,require_enabled_stream=False,preview_route_id=ref.route_id)
        assert ctx.dry_run and not ctx.persist_checkpoint
        assert len(ctx.routes)==1 and not ctx.routes[0]["enabled"]
        with pytest.raises(PreviewRequestError) as exc:
            run_route_delivery_preview(db,RouteDeliveryPreviewRequest(route_id=ref.route_id,events=[]))
        assert exc.value.detail["error_code"]=="ROUTE_DISABLED"


def test_stale_and_cross_route_ref_and_bounds(preview_fixture):
    factory,refs=preview_fixture
    ref=refs[0]
    for bad in (ref.model_copy(update={"route_updated_at":ref.route_updated_at+timedelta(seconds=1)}),
                ref.model_copy(update={"destination_id":refs[1].destination_id,
                                      "destination_updated_at":refs[1].destination_updated_at})):
        with pytest.raises(TopologyRejected):
            preview_saved_route(factory,bad,sample())
    with pytest.raises(TopologyRejected):
        preview_saved_route(factory,ref,{"items":["x"*140000]})
    with pytest.raises(TopologyRejected):
        preview_saved_route(factory,ref.model_copy(update={"max_events":100}),sample())


def test_tokenization_preview_requires_persistence_without_vault_write(preview_fixture):
    factory,refs=preview_fixture
    with factory.begin() as db:
        rule=db.scalar(select(StreamProtectionRule))
        rule.protection_mode="tokenization"
    with factory() as db:
        before=state(db)
    with pytest.raises(TopologyRejected,match="PREVIEW_PERSISTENCE_REQUIRED"):
        preview_saved_route(factory,refs[0],sample())
    with factory() as db:
        assert state(db)==before
