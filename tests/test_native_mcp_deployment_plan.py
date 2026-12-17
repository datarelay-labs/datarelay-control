"""Private catalog review: never dispatch or enable a saved Stream."""
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from app.checkpoints.models import Checkpoint
from app.config_concurrency import as_utc
from app.destinations.models import Destination
from app.native_mcp.deployment_action_review import CheckpointReference, review_deployment_action
from app.native_mcp.topology_plan import TopologyRejected
from app.routes.models import Route
from app.streams.models import Stream
from tests.test_native_mcp_deployment_evidence import bound_evidence, deployment_fixture
from tests.test_native_mcp_governance_plan import governance_fixture, state
from tests.test_native_mcp_transform_plan import scenario
from tests.test_native_mcp_topology_transaction import fixture_request


def checkpoint_reference(factory, ref):
    with factory() as db:
        row=db.scalar(select(Checkpoint).where(Checkpoint.stream_id==ref.stream_id))
        return (CheckpointReference(checkpoint_id=row.id, updated_at=as_utc(row.updated_at))
                if row is not None else None)


def test_deploy_review_only_selected_routes_and_stream(bound_evidence):
    factory, ref, make_sample = bound_evidence
    checkpoint = checkpoint_reference(factory,ref)
    sample = make_sample()
    with factory() as db:
        before = state(db)
    plan = review_deployment_action(factory, ref, sample, request=fixture_request(), checkpoint=checkpoint)
    assert plan.selected_route_ids == (ref.routes[0].route_id,)
    assert plan.unselected_route_ids == (ref.routes[1].route_id,)
    assert {(c.entity_type,c.entity_id,c.field) for c in plan.review.changes} == {
        ("ROUTE",ref.routes[0].route_id,"enabled"), ("ROUTE",ref.routes[0].route_id,"status"),
        ("STREAM",ref.stream_id,"enabled"), ("STREAM",ref.stream_id,"status")}
    assert plan.review.fingerprint == review_deployment_action(
        factory,ref,sample,request=fixture_request(),checkpoint=checkpoint).review.fingerprint
    assert not plan.executable and not plan.activated and not plan.delivery_performed
    assert not plan.checkpoint_advanced and not plan.persisted
    assert "EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED" in plan.blockers
    assert "sample@example.invalid" not in repr(plan)
    with factory() as db:
        assert state(db) == before
        assert not db.get(Stream,ref.stream_id).enabled
        assert checkpoint_reference(factory,ref)==checkpoint


def test_checkpoint_presence_revision_and_content_binding(bound_evidence):
    factory,ref,make_sample = bound_evidence
    sample=make_sample()
    with factory.begin() as db:
        cp=db.scalar(select(Checkpoint).where(Checkpoint.stream_id==ref.stream_id))
        assert cp is not None
        cp.checkpoint_value_json={"cursor":"private-fixture"}
        db.flush()
        checkpoint=CheckpointReference(checkpoint_id=cp.id,updated_at=as_utc(cp.updated_at))
    with pytest.raises(TopologyRejected,match="CHECKPOINT_REFERENCE_STALE"):
        review_deployment_action(factory,ref,sample,checkpoint=None,request=fixture_request())
    plan=review_deployment_action(factory,ref,sample,request=fixture_request(),checkpoint=checkpoint)
    assert "private-fixture" not in repr(plan)
    with factory.begin() as db:
        db.execute(update(Checkpoint).where(Checkpoint.id==checkpoint.checkpoint_id).values(
            checkpoint_value_json={"cursor":"same-revision-changed"},updated_at=checkpoint.updated_at))
    with pytest.raises(TopologyRejected,match="REVIEW_CONTENT_CHANGED"):
        review_deployment_action(factory,ref,sample,request=fixture_request(),
                                 checkpoint=checkpoint,previous=plan)
    with factory.begin() as db:
        row=db.get(Checkpoint,checkpoint.checkpoint_id)
        row.checkpoint_value_json={"cursor":"changed"}
        row.updated_at=checkpoint.updated_at+timedelta(seconds=1)
    with pytest.raises(TopologyRejected,match="CHECKPOINT_REFERENCE_STALE"):
        review_deployment_action(factory,ref,sample,request=fixture_request(),checkpoint=checkpoint)


def test_run_now_matches_all_enabled_routes_without_activation(bound_evidence):
    factory,ref,make_sample=bound_evidence
    with factory.begin() as db:
        route=db.get(Route,ref.routes[0].route_id)
        route.enabled=True
        route.status="ENABLED"
        db.flush()
        choice=ref.routes[0].model_copy(update={"route_updated_at":as_utc(route.updated_at)})
    ref=ref.model_copy(update={"routes":(choice,ref.routes[1])})
    checkpoint=checkpoint_reference(factory,ref)
    sample=make_sample()
    with factory() as db:
        before=state(db)
    with pytest.raises(TopologyRejected,match="CHECKPOINT_REFERENCE_REQUIRED"):
        review_deployment_action(factory,ref,sample,request=fixture_request(),operation="run_once")
    plan=review_deployment_action(factory,ref,sample,request=fixture_request(),checkpoint=checkpoint,operation="run_once")
    assert plan.operation=="run_once" and not plan.requires_fresh_run_now_review
    assert review_deployment_action(factory,ref,sample,request=fixture_request(),checkpoint=checkpoint,
                                   operation="run_once",previous=plan).review.fingerprint==plan.review.fingerprint
    assert not plan.review.changes and not plan.executable
    assert "RUN_NOW_DISPATCH_ADMISSION_UNVERIFIED" in plan.blockers
    with factory() as db:
        assert state(db)==before
    with factory.begin() as db:
        route=db.get(Route,ref.routes[1].route_id)
        route.enabled=True
        route.status="ENABLED"
        db.flush()
        sibling=ref.routes[1].model_copy(update={"route_updated_at":as_utc(route.updated_at)})
    changed=ref.model_copy(update={"routes":(choice,sibling)})
    with pytest.raises(TopologyRejected,match="DEPLOYMENT_CONFIGURATION_REVIEW_REQUIRED"):
        review_deployment_action(factory,changed,sample,request=fixture_request(),checkpoint=checkpoint,operation="run_once")


def test_disabled_destination_requires_separate_review(bound_evidence):
    factory,ref,make_sample=bound_evidence
    with factory.begin() as db:
        dest=db.get(Destination,ref.routes[0].destination_id)
        dest.enabled=False
        db.flush()
        choice=ref.routes[0].model_copy(update={"destination_updated_at":as_utc(dest.updated_at)})
    ref=ref.model_copy(update={"routes":(choice,ref.routes[1])})
    plan=review_deployment_action(factory,ref,make_sample(),request=fixture_request(),checkpoint=checkpoint_reference(factory,ref))
    assert "DESTINATION_ENABLEMENT_REVIEW_REQUIRED" in plan.blockers
    assert all(c.entity_type!="DESTINATION" for c in plan.review.changes)
    assert not plan.executable


def test_expired_sample_rejected(bound_evidence):
    factory,ref,make_sample=bound_evidence
    checkpoint=checkpoint_reference(factory,ref)
    with pytest.raises(TopologyRejected):
        review_deployment_action(factory,ref,replace(make_sample(),_expires_at=0),
                          request=fixture_request(),checkpoint=checkpoint)
