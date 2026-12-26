"""Read-only impact and checkpoint revision binding in isolated catalog."""
from sqlalchemy import select
import pytest

from app.checkpoints.models import Checkpoint
from app.native_mcp.deployment_action_review import review_deployment_action
from app.native_mcp.topology_plan import TopologyRejected
from tests.test_native_mcp_deployment_evidence import bound_evidence
from tests.test_native_mcp_deployment_preflight import deployment_fixture
from tests.test_native_mcp_governance_plan import governance_fixture, state
from tests.test_native_mcp_transform_plan import scenario
from tests.test_native_mcp_topology_transaction import fixture_request


def test_review_selected_only_and_no_state_change(bound_evidence):
    factory, ref, make_sample = bound_evidence
    sample = make_sample()
    with factory() as db:
        before = state(db)
    request = fixture_request()
    result = review_deployment_action(factory, ref, sample, request=request)
    assert not result.executable and result.requires_fresh_run_now_review
    assert "DESTINATION_ENABLEMENT_REVIEW_REQUIRED" in result.blockers
    assert "EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED" in result.blockers
    assert [(c.entity_type, c.entity_id, c.field) for c in result.review.changes] == [
        ("ROUTE", ref.routes[0].route_id, "enabled"),
        ("ROUTE", ref.routes[0].route_id, "status"),
        ("STREAM", ref.stream_id, "enabled"),
        ("STREAM", ref.stream_id, "status"),
    ]
    again = review_deployment_action(factory, ref, sample, request=request, previous=result)
    assert again.review.fingerprint == result.review.fingerprint
    with factory() as db:
        assert state(db) == before


def test_checkpoint_change_rejects_old_review(bound_evidence):
    factory, ref, make_sample = bound_evidence
    sample = make_sample()
    request = fixture_request()
    result = review_deployment_action(factory, ref, sample, request=request)
    with factory.begin() as db:
        checkpoint = db.scalar(select(Checkpoint).where(Checkpoint.stream_id == ref.stream_id))
        checkpoint.checkpoint_value_json = {"cursor": 43}
    with pytest.raises(TopologyRejected, match="REVIEW_CONTENT_CHANGED"):
        review_deployment_action(factory, ref, sample, request=request, previous=result)


def test_changed_selection_rejects_old_review(bound_evidence):
    factory, ref, make_sample = bound_evidence
    sample = make_sample()
    request = fixture_request()
    result = review_deployment_action(factory, ref, sample, request=request)
    other = ref.model_copy(update={"routes": tuple(
        r.model_copy(update={"selected": not r.selected}) for r in ref.routes)})
    with pytest.raises(TopologyRejected, match="REVIEW_CONTENT_CHANGED"):
        review_deployment_action(factory, other, sample, request=request, previous=result)


def test_different_sample_same_counts_rejects_old_review(bound_evidence):
    factory, ref, make_sample = bound_evidence
    sample = make_sample()
    request = fixture_request()
    result = review_deployment_action(factory, ref, sample, request=request)
    from copy import deepcopy
    from dataclasses import replace
    changed = replace(sample, _result=deepcopy(sample._result))
    changed._result.response.parsed_json["items"][0]["event"]["id"] = "changed"
    with pytest.raises(TopologyRejected, match="REVIEW_CONTENT_CHANGED"):
        review_deployment_action(factory, ref, changed, request=request, previous=result)
