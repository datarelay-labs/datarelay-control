"""Atomic product activation primitive, private DB only, not a public executor."""
from unittest.mock import patch
from datetime import timedelta
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.config_concurrency import as_utc
from app.destinations.models import Destination
from app.native_mcp.deployment_action_review import review_deployment_action, recheck_locked_deployment_action
from app.routes.models import Route
from app.native_mcp.topology_plan import TopologyRejected
from app.runtime.control_service import stage_selected_stream_start
from app.runtime.deploy_commit import DeployCommitAttempt, DeployCommitRejected, read_deploy_commit_receipt
from app.streams.models import Stream
from app.checkpoints.models import Checkpoint
from tests.test_native_mcp_deployment_evidence import bound_evidence
from tests.test_native_mcp_deployment_preflight import deployment_fixture
from tests.test_native_mcp_governance_plan import governance_fixture, state
from tests.test_native_mcp_transform_plan import scenario
from tests.test_native_mcp_topology_transaction import fixture_request


def prepared(bound_evidence):
    factory, ref, make_sample = bound_evidence
    with factory.begin() as db:
        choice = ref.routes[0]
        dest = db.get(Destination, choice.destination_id)
        dest.enabled = True
        db.flush()
        ref = ref.model_copy(update={"routes": (
            choice.model_copy(update={"destination_updated_at": as_utc(dest.updated_at)}),
            *ref.routes[1:])})
    return factory, ref, make_sample(), fixture_request()


def stage(db, ref, request, attempt=None):
    return stage_selected_stream_start(db, ref.stream_id,
        expected_updated_at=ref.stream_updated_at,
        route_revisions={r.route_id: r.route_updated_at for r in ref.routes},
        selected_route_ids=tuple(r.route_id for r in ref.routes if r.selected),
        request=request, attempt=attempt)


def test_private_atomic_selected_start(bound_evidence):
    factory, ref, sample, request = prepared(bound_evidence)
    review = review_deployment_action(factory, ref, sample, request=request)
    # The fixture explicitly exercises the product transaction primitive.
    # Readiness blockers remain; there is no MCP executor or live scheduler.
    assert "EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED" in review.blockers
    with factory() as db:
        before = db.scalar(select(Checkpoint)).checkpoint_value_json
    with factory.begin() as db:
        checked = recheck_locked_deployment_action(db, factory, ref, sample,
                                                    request=request, previous=review)
        assert checked.blockers == review.blockers
        stream = stage(db, ref, request)
        db.flush()
        assert stream.enabled and stream.status == "RUNNING"
    with factory() as db:
        assert db.get(Stream, ref.stream_id).enabled
        assert db.get(Route, ref.routes[0].route_id).enabled
        assert not db.get(Route, ref.routes[1].route_id).enabled
        assert db.scalar(select(Checkpoint)).checkpoint_value_json == before
    with pytest.raises(ValueError, match="stopped current stream"):
        with factory.begin() as db:
            stage(db, ref, request)


def test_start_failure_rolls_back_all_effects(bound_evidence):
    factory, ref, sample, request = prepared(bound_evidence)
    with factory() as db:
        before = state(db)
    with pytest.raises(RuntimeError, match="fixture start failure"):
        with factory.begin() as db:
            with patch("app.runtime.control_service.stage_stream_start", side_effect=RuntimeError("fixture start failure")):
                stage(db, ref, request)
    with factory() as db:
        assert state(db) == before
        assert not db.get(Stream, ref.stream_id).enabled
        assert all(not db.get(Route, r.route_id).enabled for r in ref.routes)


def test_stale_unselected_route_rejects_before_effects(bound_evidence):
    factory, ref, sample, request = prepared(bound_evidence)
    with factory.begin() as db:
        db.get(Route, ref.routes[1].route_id).updated_at += timedelta(seconds=1)
    with pytest.raises(ValueError, match="disabled current route"):
        with factory.begin() as db:
            stage(db, ref, request)
    with factory() as db:
        assert not db.get(Stream, ref.stream_id).enabled
        assert all(not db.get(Route, r.route_id).enabled for r in ref.routes)

def test_commit_receipt_survives_recreated_request_and_later_configuration(bound_evidence):
    factory, ref, sample, request = prepared(bound_evidence)
    review = review_deployment_action(factory, ref, sample, request=request)
    attempt = DeployCommitAttempt(ref.stream_id, str(uuid4()), review.review.fingerprint, request,
                                  review.selected_route_ids, review.unselected_route_ids)
    assert read_deploy_commit_receipt(factory, attempt) is None
    with factory() as db:
        before = db.scalar(select(Checkpoint)).checkpoint_value_json
    with factory.begin() as db:
        checked = recheck_locked_deployment_action(db, factory, ref, sample,
            request=request, previous=review, deploy_attempt=attempt)
        assert checked.blockers and not checked.executable
        # Explicit test-owned catalog effect, not approved MCP deployment.
        stage(db, ref, request, attempt)
        assert read_deploy_commit_receipt(factory, attempt) is None
    recreated = replace(attempt, request=fixture_request())
    receipt = read_deploy_commit_receipt(factory, recreated)
    assert receipt.catalog_committed and not receipt.runtime_delivery_confirmed
    assert receipt.selected_route_ids == (ref.routes[0].route_id,)
    assert receipt.unselected_route_ids == (ref.routes[1].route_id,)
    with factory.begin() as db:
        stream = db.get(Stream, ref.stream_id)
        assert receipt.stream_revision == as_utc(stream.updated_at).isoformat()
        for rid, revision in receipt.route_revisions:
            assert revision == as_utc(db.get(Route, rid).updated_at).isoformat()
        assert db.scalar(select(Checkpoint)).checkpoint_value_json == before
        # Model a later stopped catalog (private fixture, no worker).
        stream.enabled, stream.status = False, "STOPPED"
        for choice in ref.routes:
            route = db.get(Route, choice.route_id)
            route.enabled, route.status = False, "DISABLED"
        db.flush()
        current = ref.model_copy(update={"stream_updated_at": as_utc(stream.updated_at),
            "routes": tuple(r.model_copy(update={
                "route_updated_at": as_utc(db.get(Route, r.route_id).updated_at)
            }) for r in ref.routes)})
    assert read_deploy_commit_receipt(factory, recreated) == receipt
    with pytest.raises(DeployCommitRejected, match="ALREADY_RECORDED"):
        with factory.begin() as db:
            stage(db, current, recreated.request, recreated)
    with factory() as db:
        assert not db.get(Stream, ref.stream_id).enabled
        assert all(not db.get(Route, r.route_id).enabled for r in ref.routes)
        assert db.scalar(select(Checkpoint)).checkpoint_value_json == before
    with pytest.raises(DeployCommitRejected, match="CONTEXT_MISMATCH"):
        read_deploy_commit_receipt(factory, replace(recreated, review_fingerprint="a" * 64))


def test_receipt_failure_rolls_back_activation(bound_evidence):
    factory, ref, sample, request = prepared(bound_evidence)
    review = review_deployment_action(factory, ref, sample, request=request)
    attempt = DeployCommitAttempt(ref.stream_id, str(uuid4()), review.review.fingerprint, request,
                                  review.selected_route_ids, review.unselected_route_ids)
    with factory() as db:
        before = state(db)
    with pytest.raises(RuntimeError, match="fixture receipt failure"):
        with factory.begin() as db:
            recheck_locked_deployment_action(db, factory, ref, sample,
                request=request, previous=review, deploy_attempt=attempt)
            with patch("app.runtime.control_service.stage_deploy_commit_receipt",
                       side_effect=RuntimeError("fixture receipt failure")):
                stage(db, ref, request, attempt)
    assert read_deploy_commit_receipt(factory, attempt) is None
    with factory() as db:
        assert state(db) == before
        assert not db.get(Stream, ref.stream_id).enabled
        assert all(not db.get(Route, r.route_id).enabled for r in ref.routes)


def test_wrong_deploy_attempt_refused_under_locked_review(bound_evidence):
    factory, ref, sample, request = prepared(bound_evidence)
    review = review_deployment_action(factory, ref, sample, request=request)
    attempt = DeployCommitAttempt(ref.stream_id, str(uuid4()), "f"*64, request,
                                  review.selected_route_ids, review.unselected_route_ids)
    with pytest.raises(TopologyRejected, match="DEPLOY_COMMIT_CONTEXT_MISMATCH"):
        with factory.begin() as db:
            recheck_locked_deployment_action(db, factory, ref, sample,
                request=request, previous=review, deploy_attempt=attempt)
    assert read_deploy_commit_receipt(factory, attempt) is None


def test_deploy_attempt_cannot_change_selected_routes(bound_evidence):
    factory, ref, sample, request = prepared(bound_evidence)
    review = review_deployment_action(factory, ref, sample, request=request)
    attempt = DeployCommitAttempt(ref.stream_id, str(uuid4()), review.review.fingerprint, request,
                                  review.unselected_route_ids, review.selected_route_ids)
    with pytest.raises(TopologyRejected, match="DEPLOY_COMMIT_CONTEXT_MISMATCH"):
        with factory.begin() as db:
            recheck_locked_deployment_action(db, factory, ref, sample,
                request=request, previous=review, deploy_attempt=attempt)
    with pytest.raises(DeployCommitRejected, match="CONTEXT_MISMATCH"):
        with factory.begin() as db:
            stage(db, ref, request, attempt)
    assert read_deploy_commit_receipt(factory, attempt) is None
    with factory() as db:
        assert not db.get(Stream, ref.stream_id).enabled
        assert all(not db.get(Route, r.route_id).enabled for r in ref.routes)
