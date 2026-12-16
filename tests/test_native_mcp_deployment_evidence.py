"""Private catalog evaluation of existing Discovery sample, no network."""
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.config_concurrency import as_utc
from app.http.bounded_probe import ApprovedProbeRoute
from app.mappings.models import Mapping
from app.native_mcp import deployment_evidence as evidence
from app.native_mcp.connector_reference import HttpDiscoveryDraft
from app.native_mcp.discovery_session import fetch_bound_sample
from app.native_mcp.topology_plan import TopologyRejected
from app.protection.models import StreamPolicyRule
from app.streams.models import Stream
from tests.test_native_mcp_deployment_preflight import deployment_fixture
from tests.test_native_mcp_governance_plan import governance_fixture, state
from tests.test_native_mcp_transform_plan import scenario
from tests.test_native_mcp_discovery_analysis import response


@pytest.fixture
def bound_evidence(deployment_fixture):
    factory,ref=deployment_fixture
    def make_sample(endpoint="/events",count=12):
        data={"items":[{"event":{"id":str(i),"email":"sample@example.invalid"}}
                       for i in range(count)]}
        with factory() as db:
            with patch("app.native_mcp.discovery_session.run_http_api_test",return_value=response(data)):
                return fetch_bound_sample(db,HttpDiscoveryDraft(reference=ref.reference,endpoint=endpoint),
                    ApprovedProbeRoute("https://fixture.invalid"+endpoint,"127.0.0.1"))
    return factory,ref,make_sample


def test_selected_routes_actual_pipeline_same_snapshot(bound_evidence):
    factory,ref,make_sample=bound_evidence
    sample=make_sample()
    ref=ref.model_copy(update={"routes":tuple(r.model_copy(update={"selected":True})
                                              for r in ref.routes)})
    with factory() as db:
        before=state(db)
    # No source fetch during evidence evaluation.
    with patch("app.native_mcp.discovery_session.run_http_api_test") as probe:
        result=evidence.evaluate_deployment_evidence(factory,ref,sample)
        probe.assert_not_called()
    assert result.configuration.configuration_checks_passed
    assert result.sample_records==12
    assert result.source_request.static_plan_matched
    assert result.source_request.checkpoint_independent_request
    assert not result.source_request.sample_request_metadata_matched
    assert result.source_reference_and_endpoint_matched and result.record_selection_verified
    assert [r.evaluated_events for r in result.routes]==[10,10]
    assert [r.policy_allows_delivery for r in result.routes]==[True,False]
    assert result.routes[0].formatted_messages>0 and result.routes[1].formatted_messages==0
    assert all(r.evaluation_passed for r in result.routes)
    assert not result.deployment_ready and not result.persisted and not result.activated
    assert not result.delivery_performed and not result.checkpoint_advanced
    assert "RUNTIME_SOURCE_REQUEST_UNVERIFIED" in result.unverified_evidence
    assert "SYNC_POSITION_UNVERIFIED" in result.unverified_evidence
    assert "DESTINATION_RECEIPT_UNVERIFIED" in result.unverified_evidence
    assert "sample@example.invalid" not in repr(result)
    with factory() as db:
        assert state(db)==before


def test_unselected_route_not_evaluated(bound_evidence):
    factory,ref,make_sample=bound_evidence
    result=evidence.evaluate_deployment_evidence(factory,ref,make_sample())
    assert [r.route_id for r in result.routes]==[ref.routes[0].route_id]


@pytest.mark.parametrize("kind",["endpoint","expired","short"])
def test_inapplicable_sample_rejected(bound_evidence,kind):
    factory,ref,make_sample=bound_evidence
    sample=make_sample(endpoint="/other" if kind=="endpoint" else "/events",
                       count=5 if kind=="short" else 12)
    if kind=="expired":
        sample=replace(sample,_expires_at=0)
    with patch("app.native_mcp.deployment_evidence.run_e2e_draft_preview") as pipeline:
        with pytest.raises(TopologyRejected):
            evidence.evaluate_deployment_evidence(factory,ref,sample)
        pipeline.assert_not_called()


def test_rule_revision_stale_before_pipeline(bound_evidence):
    factory,ref,make_sample=bound_evidence
    sample=make_sample()
    with factory.begin() as db:
        db.scalar(select(StreamPolicyRule)).updated_at+=timedelta(seconds=1)
    with patch("app.native_mcp.deployment_evidence.run_e2e_draft_preview") as pipeline:
        with pytest.raises(TopologyRejected,match="TRANSFORM_REVISION_STALE"):
            evidence.evaluate_deployment_evidence(factory,ref,sample)
        pipeline.assert_not_called()


@pytest.mark.parametrize("kind",["request_override","record_mismatch"])
def test_saved_request_or_extraction_mismatch(bound_evidence,kind):
    factory,ref,make_sample=bound_evidence
    sample=make_sample()
    with factory.begin() as db:
        row=db.get(Stream,ref.stream_id)
        changes={"params":{"limit":"1"}} if kind=="request_override" else {"event_root_path":"$.different"}
        row.config_json={**row.config_json,**changes}
        db.flush()
        ref=ref.model_copy(update={"stream_updated_at":as_utc(row.updated_at)})
    with patch("app.native_mcp.deployment_evidence.run_e2e_draft_preview") as pipeline:
        with pytest.raises(TopologyRejected,match="RUNTIME_REQUEST_REVIEW_REQUIRED" if kind=="request_override"
                           else "RECORD_SELECTION_MISMATCH"):
            evidence.evaluate_deployment_evidence(factory,ref,sample)
        pipeline.assert_not_called()
