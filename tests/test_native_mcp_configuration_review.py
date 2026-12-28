"""Private PostgreSQL exact review and apply qualification."""
from dataclasses import replace
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy.orm import sessionmaker

from app.auth.role_guard import AuthContext
from app.native_mcp.topology_plan import TopologyRejected
from app.native_mcp.topology_update import (
    review_topology_update, apply_reviewed_topology_update, TopologyUpdateReceipt,
)
from app.streams.models import Stream
from tests.test_native_mcp_topology_update import edit_scenario, snapshot
from tests.test_native_mcp_topology_transaction import fixture_request


def test_exact_dry_run_and_committed_receipt(edit_scenario):
    factory,draft=edit_scenario
    with factory() as db:
        before=snapshot(db,draft)
    review=review_topology_update(factory,draft,request=fixture_request())
    assert not review.persisted and not review.activated and not review.delivery_performed
    assert len(review.fingerprint)==64
    assert {(x.entity_type,x.field):(x.before,x.after) for x in review.changes}=={
        ("STREAM","name"):("old stream","new stream"),
        ("STREAM","polling_interval"):(60,300),
        ("ROUTE","name"):("old route","new route"),
        ("ROUTE","failure_policy"):("LOG_AND_CONTINUE","RETRY_AND_BACKOFF"),
        ("DESTINATION","name"):("reused fixture destination","new receiver"),
    }
    with factory() as db:
        assert snapshot(db,draft)==before
    receipt=apply_reviewed_topology_update(factory,draft,review=review,request=fixture_request())
    assert receipt.persisted and not receipt.activated
    assert receipt.review_fingerprint==review.fingerprint
    with factory() as db:
        after=snapshot(db,draft)
        assert after[:2]==("new stream",300)
        assert after[15:17]==before[15:17]
        assert after[-1]["platform_config_versions"]==3


@pytest.mark.parametrize("kind",["draft","actor","context","diff","fingerprint","missing"])
def test_changed_review_rejected_before_writes(edit_scenario,kind):
    factory,draft=edit_scenario
    request=fixture_request()
    review=review_topology_update(factory,draft,request=request)
    with factory() as db:
        before=snapshot(db,draft)
    target=factory
    if kind=="draft":
        draft=draft.model_copy(update={"stream":draft.stream.model_copy(update={"polling_interval":600})})
    elif kind=="actor":
        request=fixture_request()
        request.state.auth=AuthContext(username="other-operator",role="OPERATOR",source="dev_header",user_id=124)
    elif kind=="context":
        target=sessionmaker(bind=factory.kw["bind"],autoflush=False)
    elif kind=="diff":
        review=replace(review,changes=review.changes[:-1])
    elif kind=="fingerprint":
        review=replace(review,fingerprint="0"*64)
    else:
        review=None
    with pytest.raises(TopologyRejected,match="REVIEW_"):
        apply_reviewed_topology_update(target,draft,review=review,request=request)
    with factory() as db:
        assert snapshot(db,draft)==before


def test_stale_actual_revision_rejected(edit_scenario):
    factory,draft=edit_scenario
    review=review_topology_update(factory,draft,request=fixture_request())
    with factory.begin() as db:
        stream=db.get(Stream,draft.stream.stream_id)
        stream.name="other change"
        stream.updated_at+=timedelta(seconds=1)
    with factory() as db: before=snapshot(db,draft)
    with pytest.raises(TopologyRejected):
        apply_reviewed_topology_update(factory,draft,review=review,request=fixture_request())
    with factory() as db: assert snapshot(db,draft)==before


def test_same_revision_changed_before_value_detected(edit_scenario):
    factory,draft=edit_scenario
    review=review_topology_update(factory,draft,request=fixture_request())
    # Simulate a legacy writer that does not advance the revision.
    with factory.begin() as db:
        from sqlalchemy import update
        db.execute(update(Stream).where(Stream.id==draft.stream.stream_id).values(
            name="legacy changed value",updated_at=draft.stream.updated_at))
    with factory() as db: before=snapshot(db,draft)
    with pytest.raises(TopologyRejected,match="REVIEW_CONTENT_CHANGED"):
        apply_reviewed_topology_update(factory,draft,review=review,request=fixture_request())
    with factory() as db: assert snapshot(db,draft)==before


def test_competing_reviewed_requests_only_one_commit(edit_scenario):
    factory,draft=edit_scenario
    review=review_topology_update(factory,draft,request=fixture_request())
    barrier=Barrier(2)
    def attempt():
        barrier.wait(timeout=3)
        try:
            return apply_reviewed_topology_update(factory,draft,review=review,request=fixture_request())
        except TopologyRejected as exc:
            return exc.code
    with ThreadPoolExecutor(max_workers=2) as pool:
        fs=[pool.submit(attempt) for _ in range(2)]
        results=[f.result(timeout=12) for f in fs]
    assert sum(isinstance(r,TopologyUpdateReceipt) for r in results)==1
    with factory() as db:
        assert snapshot(db,draft)[-1]["platform_config_versions"]==3


from tests.test_native_mcp_topology_transaction import scenario as topology_scenario
from tests.test_native_mcp_transform_plan import scenario as transform_scenario
from tests.test_native_mcp_governance_plan import governance_fixture
# governance_fixture requests the fixture named scenario from its module.
scenario = transform_scenario


def test_reviewed_create_binds_exact_prepared_payload(topology_scenario):
    from app.native_mcp.topology_transaction import review_disabled_topology, apply_reviewed_disabled_topology
    from tests.test_native_mcp_topology_transaction import counts
    factory,draft,sample=topology_scenario
    with factory() as db: before=counts(db)
    review=review_disabled_topology(factory,draft,request=fixture_request(),sample=sample)
    assert sum(x.action=="CREATE_DISABLED" and x.scope=="ROUTE" for x in review.changes)==2
    with factory() as db: assert counts(db)==before
    bad=draft.model_copy(update={"stream":draft.stream.model_copy(update={"polling_interval":600})})
    with pytest.raises(TopologyRejected,match="REVIEW_CONTENT_CHANGED"):
        apply_reviewed_disabled_topology(factory,bad,review=review,request=fixture_request(),sample=sample)
    with factory() as db: assert counts(db)==before
    receipt=apply_reviewed_disabled_topology(factory,draft,review=review,request=fixture_request(),sample=sample)
    assert receipt.review_fingerprint==review.fingerprint and not receipt.activated


def test_reviewed_transform_exact_payload(transform_scenario):
    from app.native_mcp.transform_plan import review_transform, apply_reviewed_transform
    from tests.test_native_mcp_transform_plan import snapshot as transform_snapshot
    factory,draft=transform_scenario
    with factory() as db: before=transform_snapshot(db)
    review=review_transform(factory,draft,request=fixture_request())
    assert len(review.changes)==4
    with factory() as db: assert transform_snapshot(db)==before
    bad=draft.model_copy(update={"global_mapping":{"different":"$.id"}})
    with pytest.raises(TopologyRejected,match="REVIEW_CONTENT_CHANGED"):
        apply_reviewed_transform(factory,bad,review=review,request=fixture_request())
    with factory() as db: assert transform_snapshot(db)==before
    receipt=apply_reviewed_transform(factory,draft,review=review,request=fixture_request())
    assert receipt.review_fingerprint==review.fingerprint and not receipt.activated


def test_reviewed_governance_exact_payload(governance_fixture):
    from app.native_mcp.governance_plan import review_governance, apply_reviewed_governance
    from tests.test_native_mcp_governance_plan import state
    factory,draft=governance_fixture
    with factory() as db: before=state(db)
    review=review_governance(factory,draft,request=fixture_request())
    assert len(review.changes)==9
    with factory() as db: assert state(db)==before
    rule=draft.create.policy[0].model_copy(update={"action_type":"quarantine"})
    bad=draft.model_copy(update={"create":draft.create.model_copy(update={"policy":(rule,)})})
    with pytest.raises(TopologyRejected,match="REVIEW_CONTENT_CHANGED"):
        apply_reviewed_governance(factory,bad,review=review,request=fixture_request())
    with factory() as db: assert state(db)==before
    receipt=apply_reviewed_governance(factory,draft,review=review,request=fixture_request())
    assert receipt.review_fingerprint==review.fingerprint and not receipt.activated


def test_reviewed_creation_rejects_changed_discovery_projection(topology_scenario):
    from unittest.mock import patch
    from app.native_mcp.topology_transaction import review_disabled_topology, apply_reviewed_disabled_topology
    from app.native_mcp.connector_reference import HttpDiscoveryDraft
    from app.native_mcp.discovery_session import fetch_bound_sample
    from app.http.bounded_probe import ApprovedProbeRoute
    from tests.test_native_mcp_discovery_analysis import response
    from tests.test_native_mcp_topology_transaction import counts
    factory,draft,sample=topology_scenario
    review=review_disabled_topology(factory,draft,request=fixture_request(),sample=sample)
    with factory() as db:
        before=counts(db)
        with patch("app.native_mcp.discovery_session.run_http_api_test",return_value=response(
                {"items":[{"id":i,"different_field":True} for i in range(12)]})):
            changed=fetch_bound_sample(db,HttpDiscoveryDraft(reference=draft.reference,endpoint="/events"),
                ApprovedProbeRoute("https://fixture.invalid/events","127.0.0.1"))
    with pytest.raises(TopologyRejected,match="REVIEW_CONTENT_CHANGED"):
        apply_reviewed_disabled_topology(factory,draft,review=review,request=fixture_request(),sample=changed)
    with factory() as db: assert counts(db)==before
