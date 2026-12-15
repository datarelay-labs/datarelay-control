"""Bind reviewed catalog and checkpoint to the existing manual-run admission."""
from datetime import timedelta
from uuid import uuid4
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.checkpoints.models import Checkpoint
from app.config_concurrency import as_utc
from app.destinations.models import Destination
from app.native_mcp.deployment_action_review import (
    CheckpointReference, capture_reviewed_run_context, review_deployment_action,
)
from app.native_mcp.topology_plan import TopologyRejected
from app.routes.models import Route
from app.runners.stream_runner import StreamRunner
from app.runtime.manual_run_attempt import ManualRunAttempt
from tests.test_native_mcp_deployment_evidence import bound_evidence
from tests.test_native_mcp_deployment_preflight import deployment_fixture
from tests.test_native_mcp_governance_plan import governance_fixture, state
from tests.test_native_mcp_transform_plan import scenario
from tests.test_native_mcp_topology_transaction import fixture_request


def prepare(bound_evidence, absent=False):
    factory, ref, make_sample = bound_evidence
    with factory.begin() as db:
        r = ref.routes[0]
        route, dest = db.get(Route, r.route_id), db.get(Destination, r.destination_id)
        route.enabled, route.status, dest.enabled = True, "ENABLED", True
        cp = db.scalar(select(Checkpoint).where(Checkpoint.stream_id == ref.stream_id))
        if absent:
            db.delete(cp)
        db.flush()
        ref = ref.model_copy(update={"routes": (r.model_copy(update={
            "route_updated_at": as_utc(route.updated_at),
            "destination_updated_at": as_utc(dest.updated_at)}), *ref.routes[1:])})
        position = None if absent else CheckpointReference(
            checkpoint_id=cp.id, updated_at=as_utc(cp.updated_at))
    sample, request = make_sample(), fixture_request()
    review = review_deployment_action(factory, ref, sample, request=request,
                                      operation="run_once", checkpoint=position)
    return factory, ref, sample, request, review


class StopBeforeDispatch(Exception):
    pass


@pytest.mark.parametrize("absent", [False, True])
def test_capture_under_actual_admission(bound_evidence, absent):
    factory, ref, sample, request, review = prepare(bound_evidence, absent)
    with factory() as db:
        before = state(db)
    with pytest.raises(TopologyRejected, match="RUN_NOW_ADMISSION_REQUIRED"):
        capture_reviewed_run_context(factory, ref, sample, request=request, previous=review)
    runner = StreamRunner()
    attempt = ManualRunAttempt(ref.stream_id, str(uuid4()), review.review.fingerprint, request)

    def load():
        assert StreamRunner.is_loading_admitted_context(ref.stream_id)
        context, checked = capture_reviewed_run_context(factory, ref, sample,
                                                        request=request, previous=review, attempt=attempt)
        assert checked.review.fingerprint == review.review.fingerprint
        assert checked.blockers == review.blockers and not checked.executable
        assert [r["id"] for r in context.routes] == [ref.routes[0].route_id]
        assert (context.checkpoint["value"] is None) is absent
        with patch("app.runners.stream_runner.run_with_db") as reread:
            assert runner._resolve_checkpoint(runtime_checkpoint=context.checkpoint,
                                              stream_id=ref.stream_id)[1] == context.checkpoint["value"]
            reread.assert_not_called()
        raise StopBeforeDispatch()

    with pytest.raises(StopBeforeDispatch):
        runner.run({"id": ref.stream_id}, context_loader=load, manual_attempt=attempt)
    assert not StreamRunner.is_loading_admitted_context(ref.stream_id)
    assert not StreamRunner.is_lock_held(ref.stream_id)
    with factory() as db:
        assert state(db) == before


def test_stale_review_refused_under_admission(bound_evidence):
    factory, ref, sample, request, review = prepare(bound_evidence)
    with factory.begin() as db:
        db.get(Route, ref.routes[0].route_id).updated_at += timedelta(seconds=1)
    with pytest.raises(TopologyRejected, match="DEPLOYMENT_REFERENCE_STALE"):
        StreamRunner().run({"id": ref.stream_id}, context_loader=lambda:
            capture_reviewed_run_context(factory, ref, sample, request=request, previous=review))
    assert not StreamRunner.is_lock_held(ref.stream_id)


def test_worker_ownership_not_ignored(bound_evidence):
    factory, ref, sample, request, review = prepare(bound_evidence)
    assert StreamRunner.try_acquire_worker_ownership(ref.stream_id)
    try:
        with pytest.raises(TopologyRejected, match="DEPLOYMENT_CONFIGURATION_REVIEW_REQUIRED"):
            StreamRunner().run({"id": ref.stream_id}, context_loader=lambda:
                capture_reviewed_run_context(factory, ref, sample, request=request, previous=review))
        assert StreamRunner.is_worker_ownership_held(ref.stream_id)
        assert not StreamRunner.is_lock_held(ref.stream_id)
    finally:
        StreamRunner.release_worker_ownership(ref.stream_id)


def test_wrong_attempt_fingerprint_rejected_before_reservation(bound_evidence):
    factory, ref, sample, request, review = prepare(bound_evidence)
    attempt = ManualRunAttempt(ref.stream_id, str(uuid4()), "f" * 64, request)
    with factory() as db:
        before = state(db)
    with pytest.raises(TopologyRejected, match="RUN_NOW_ATTEMPT_CONTEXT_MISMATCH"):
        StreamRunner().run({"id": ref.stream_id}, manual_attempt=attempt, context_loader=lambda:
            capture_reviewed_run_context(factory, ref, sample, request=request, previous=review,
                                         attempt=attempt))
    assert not StreamRunner.is_lock_held(ref.stream_id)
    with factory() as db:
        assert state(db) == before
