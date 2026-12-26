"""Revalidate existing deployment review inside the future writer's transaction."""
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.checkpoints.models import Checkpoint
from app.native_mcp.deployment_action_review import (
    recheck_locked_deployment_action, review_deployment_action,
)
from app.native_mcp.topology_plan import TopologyRejected
from app.routes.models import Route
from app.streams.models import Stream
from tests.test_native_mcp_deployment_evidence import bound_evidence, deployment_fixture
from tests.test_native_mcp_governance_plan import governance_fixture, state
from tests.test_native_mcp_transform_plan import scenario
from tests.test_native_mcp_topology_transaction import fixture_request


def test_locked_recheck_retains_row_locks_without_activation(bound_evidence):
    factory, ref, make_sample = bound_evidence
    sample, request = make_sample(), fixture_request()
    previous = review_deployment_action(factory, ref, sample, request=request)
    with factory() as db:
        before = state(db)
    with factory.begin() as db:
        result = recheck_locked_deployment_action(db, factory, ref, sample,
                                                   request=request, previous=previous)
        assert result.review.fingerprint == previous.review.fingerprint
        assert not result.executable and not result.activated
        assert "EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED" in result.blockers
        for model, key in ((Stream, ref.stream_id), (Route, ref.routes[0].route_id)):
            with factory() as concurrent:
                with pytest.raises(OperationalError):
                    concurrent.execute(select(model.id).where(model.id == key)
                                       .with_for_update(nowait=True)).all()
    with factory.begin() as db:
        assert state(db) == before
        assert db.execute(select(Stream.id).where(Stream.id == ref.stream_id)
                          .with_for_update(nowait=True)).scalar_one() == ref.stream_id


def test_locked_recheck_rejects_checkpoint_change(bound_evidence):
    factory, ref, make_sample = bound_evidence
    sample, request = make_sample(), fixture_request()
    previous = review_deployment_action(factory, ref, sample, request=request)
    with factory.begin() as db:
        cp = db.scalar(select(Checkpoint).where(Checkpoint.stream_id == ref.stream_id))
        cp.updated_at += timedelta(seconds=1)
    with pytest.raises(TopologyRejected, match="CHECKPOINT_REFERENCE_STALE"):
        with factory.begin() as db:
            recheck_locked_deployment_action(db, factory, ref, sample,
                                               request=request, previous=previous)
    with factory.begin() as db:
        assert not db.get(Stream, ref.stream_id).enabled
        assert db.execute(select(Stream.id).where(Stream.id == ref.stream_id)
                          .with_for_update(nowait=True)).scalar_one() == ref.stream_id


def test_locked_recheck_rejects_route_revision_change(bound_evidence):
    factory, ref, make_sample = bound_evidence
    sample, request = make_sample(), fixture_request()
    previous = review_deployment_action(factory, ref, sample, request=request)
    with factory.begin() as db:
        route = db.get(Route, ref.routes[0].route_id)
        route.updated_at += timedelta(seconds=1)
    with pytest.raises(TopologyRejected, match="DEPLOYMENT_REFERENCE_STALE"):
        with factory.begin() as db:
            recheck_locked_deployment_action(db, factory, ref, sample,
                                               request=request, previous=previous)
