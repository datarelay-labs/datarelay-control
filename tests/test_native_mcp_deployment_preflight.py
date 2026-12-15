"""Read-only deployment preflight over private product catalog fixtures."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.config_concurrency import as_utc
from app.destinations.models import Destination
from app.native_mcp import deployment_preflight as pf
from app.native_mcp.governance_plan import persist_governance, FAMILIES, RuleInventory
from app.native_mcp.topology_plan import TopologyRejected
from app.protection.models import StreamPolicyRule
from app.routes.models import Route
from app.streams.models import Stream
from tests.test_native_mcp_governance_plan import governance_fixture, state
from tests.test_native_mcp_transform_plan import scenario
from tests.test_native_mcp_topology_transaction import fixture_request


@pytest.fixture
def deployment_fixture(governance_fixture):
    factory,draft=governance_fixture
    receipt=persist_governance(factory,draft,request=fixture_request())
    def inventory(scope,scope_id):
        return RuleInventory(**{family:tuple(r.revision for r in receipt.created
            if r.scope==scope and r.scope_id==scope_id and r.family==family)
            for family in FAMILIES})
    with factory.begin() as db:
        stream=db.get(Stream,draft.stream_id)
        stream.config_json={**stream.config_json,"method":"GET"}
        db.flush()
        refs=[]
        for i,choice in enumerate(draft.routes):
            row=db.get(Route,choice.route_id)
            dest=db.get(Destination,row.destination_id)
            refs.append(pf.DeployRouteReference(route_id=row.id,route_updated_at=as_utc(row.updated_at),
                destination_id=dest.id,destination_updated_at=as_utc(dest.updated_at),
                transform=choice.transform,rules=inventory("route",row.id),selected=i==0))
        ref=pf.DeploymentReference(reference=draft.reference,stream_id=stream.id,
            stream_updated_at=as_utc(stream.updated_at),transform=draft.transform,
            rules=inventory("stream",stream.id),routes=tuple(refs))
    return factory,ref


def test_configuration_pass_is_not_deployment_permission(deployment_fixture):
    factory,ref=deployment_fixture
    with factory() as db:
        before=state(db)
        stream=db.get(Stream,ref.stream_id)
        original=(stream.enabled,stream.status,stream.updated_at)
    result=pf.preflight_deployment(factory,ref)
    assert result.configuration_checks_passed
    assert not result.deployment_ready and not result.activated
    assert not result.delivery_performed and not result.persisted
    assert "DESTINATION_RECEIPT_UNVERIFIED" in result.unverified_evidence
    assert "CURRENT_SOURCE_TEST_UNVERIFIED" in result.unverified_evidence
    assert "EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED" in result.unverified_evidence
    assert [r.selected for r in result.routes]==[True,False]
    assert [r.transform_status for r in result.routes]==["Inherited","Overridden"]
    assert [r.policy_status for r in result.routes]==["Inherited","Overridden"]
    with factory() as db:
        assert state(db)==before
        stream=db.get(Stream,ref.stream_id)
        assert (stream.enabled,stream.status,stream.updated_at)==original


def test_missing_route_inventory_and_stale_governance_rejected(deployment_fixture):
    factory,ref=deployment_fixture
    with pytest.raises(TopologyRejected,match="ROUTE_INVENTORY_CHANGED"):
        pf.preflight_deployment(factory,ref.model_copy(update={"routes":ref.routes[:1]}))
    with factory.begin() as db:
        row=db.scalar(select(StreamPolicyRule))
        row.updated_at+=timedelta(seconds=1)
    with pytest.raises(TopologyRejected,match="TRANSFORM_REVISION_STALE"):
        pf.preflight_deployment(factory,ref)


def test_invalid_selected_destination_blocked(deployment_fixture):
    factory,ref=deployment_fixture
    with factory.begin() as db:
        dest=db.get(Destination,ref.routes[0].destination_id)
        dest.config_json={"url":"invalid"}
        db.flush()
        revision=as_utc(dest.updated_at)
    choice=ref.routes[0].model_copy(update={"destination_updated_at":revision})
    result=pf.preflight_deployment(factory,ref.model_copy(update={"routes":(choice,ref.routes[1])}))
    assert not result.configuration_checks_passed
    assert "DESTINATION_CONFIG_INVALID" in result.routes[0].blockers
    assert not result.deployment_ready


def test_enabled_sibling_cannot_be_silently_deployed(deployment_fixture):
    factory,ref=deployment_fixture
    with factory.begin() as db:
        row=db.get(Route,ref.routes[1].route_id)
        row.enabled=True
        row.status="ENABLED"
        db.flush()
        revision=as_utc(row.updated_at)
    sibling=ref.routes[1].model_copy(update={"route_updated_at":revision})
    result=pf.preflight_deployment(factory,ref.model_copy(update={"routes":(ref.routes[0],sibling)}))
    assert not result.configuration_checks_passed
    assert "DISABLED_ROUTE_INVENTORY_REQUIRED" in result.configuration_blockers


def test_local_runtime_owner_and_explicit_selection(deployment_fixture,monkeypatch):
    factory,ref=deployment_fixture
    monkeypatch.setattr(pf,"is_stream_runtime_active",lambda **kwargs:True)
    result=pf.preflight_deployment(factory,ref)
    assert "STREAM_RUNTIME_OWNER_ACTIVE" in result.configuration_blockers
    none_selected=tuple(r.model_copy(update={"selected":False}) for r in ref.routes)
    with pytest.raises(TopologyRejected):
        pf.preflight_deployment(factory,ref.model_copy(update={"routes":none_selected}))

def test_explicit_raw_mapping_not_accidental_empty(deployment_fixture):
    from app.mappings.models import Mapping
    from app.native_mcp.transform_plan import RowRevision
    factory,ref=deployment_fixture
    for fields,expected in (({},False),({"unmapped_fields_policy":"pass_through"},True)):
        with factory.begin() as db:
            row=db.scalar(select(Mapping).where(Mapping.stream_id==ref.stream_id))
            row.field_mappings_json=fields
            db.flush()
            revision=RowRevision(row_id=row.id,updated_at=as_utc(row.updated_at))
        current=ref.model_copy(update={"transform":ref.transform.model_copy(update={"mapping":revision})})
        result=pf.preflight_deployment(factory,current)
        raw=result.routes[0]
        assert raw.mapping_count==0 and raw.explicit_raw_mapping is expected
        assert ("MAPPED_OUTPUT_REVIEW_REQUIRED" in raw.blockers) is not expected
        assert result.configuration_checks_passed is expected
        assert not result.deployment_ready and not result.delivery_performed
