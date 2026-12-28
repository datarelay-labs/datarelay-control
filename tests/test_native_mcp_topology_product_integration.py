"""Existing product API persistence/readback of internal topology payloads.

Requires the repository's isolated PostgreSQL pytest catalog. This is not
an external MCP write tool, atomic apply, public UI or actual delivery test.
"""
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from app.checkpoints.models import Checkpoint
from app.connectors.models import Connector
from app.database import get_db, get_db_read_bounded
from app.destinations.models import Destination
from app.main import app
from app.native_mcp.connector_reference import read_saved_http_reference
from app.native_mcp.topology_plan import ExistingStream, TopologyDraft, prepare_topology, TopologyRejected
from app.platform_admin.models import PlatformConfigVersion
from app.routes.models import Route
from app.sources.models import Source
from app.streams.models import Stream
from app.streams.repository import get_enabled_stream_ids
from app.config_concurrency import as_utc
from tests.test_native_mcp_topology_plan import new_stream, new_route, saved_route
from app.native_mcp.topology_plan import ExistingDestination


@pytest.fixture
def client(db_session):
    def override():
        yield db_session
    for dependency in (get_db, get_db_read_bounded):
        app.dependency_overrides[dependency] = override
    try:
        yield TestClient(app)
    finally:
        for dependency in (get_db, get_db_read_bounded):
            app.dependency_overrides.pop(dependency, None)


def seed(db):
    c = Connector(name="native-mcp-topology-fixture", status="STOPPED")
    db.add(c)
    db.flush()
    s = Source(connector_id=c.id, source_type="HTTP_API_POLLING",
               config_json={"base_url":"https://fixture.invalid"},auth_json={"auth_type":"no_auth"},enabled=True)
    d = Destination(name="reused fixture destination",destination_type="WEBHOOK_POST",
                    config_json={"url":"https://receiver.invalid","headers":{"Authorization":"fixture-only"}},
                    rate_limit_json={},enabled=True)
    db.add_all([s,d])
    db.commit()
    db.refresh(s)
    db.refresh(d)
    return read_saved_http_reference(db,c.id),d


def planned_route(destination):
    return saved_route().model_copy(update={"destination":ExistingDestination(
        destination_id=destination.id,updated_at=as_utc(destination.updated_at))})


def post(client,path,payload):
    result=client.post("/api/v1/"+path+"/",json=payload.model_dump(mode="json",exclude_none=True))
    assert result.status_code==201, result.text
    return result.json()


def persist_routes(client,plan,stream_id):
    ids=[]
    for route in plan.routes:
        destination_id=route.destination_id
        if route.destination_create is not None:
            destination=post(client,"destinations",route.destination_create)
            assert destination["enabled"] is False
            destination_id=destination["id"]
        row=post(client,"routes",route.create_request(stream_id,destination_id))
        assert row["enabled"] is False and row["status"]=="DISABLED"
        ids.append(row["id"])
    return ids


def test_new_topology_product_persistence_and_scheduler_readback(db_session,client):
    from app.native_mcp.connector_reference import HttpDiscoveryDraft
    from app.native_mcp.discovery_session import fetch_bound_sample
    from app.http.bounded_probe import ApprovedProbeRoute
    from tests.test_native_mcp_discovery_analysis import response
    from unittest.mock import patch

    reference,destination=seed(db_session)
    sample_draft=HttpDiscoveryDraft(reference=reference,endpoint="/events")
    with patch("app.native_mcp.discovery_session.run_http_api_test",return_value=response(
            {"items":[{"id":i,"data":"fixture-only"} for i in range(12)]})):
        sample=fetch_bound_sample(db_session,sample_draft,
                    ApprovedProbeRoute("https://fixture.invalid/events","127.0.0.1"))
    draft=TopologyDraft(reference=reference,stream=new_stream(),
                        routes=(new_route(),planned_route(destination)))
    plan=prepare_topology(db_session,draft,sample=sample)
    assert db_session.scalar(select(Stream.id)) is None
    stream=post(client,"streams",plan.stream_create)
    sid=stream["id"]
    routes=persist_routes(client,plan,sid)
    saved=client.get(f"/api/v1/streams/{sid}").json()
    assert saved["enabled"] is False and saved["status"]=="STOPPED"
    assert saved["polling_interval"]==60 and saved["source_id"]==reference.source_id
    assert saved["config_json"]["union_schema"]["total_events"]==12
    assert "fixture-only" not in str(saved)
    assert db_session.execute(select(Stream.id)).all()==[(sid,)]
    assert db_session.execute(select(Route.stream_id).order_by(Route.id)).all()==[(sid,),(sid,)]
    assert {client.get(f"/api/v1/routes/{rid}").json()["stream_id"] for rid in routes}=={sid}
    assert sid not in get_enabled_stream_ids(db_session)
    assert db_session.scalar(select(Checkpoint).where(Checkpoint.stream_id==sid)) is None
    assert len(db_session.scalars(select(PlatformConfigVersion)).all())==4
    assert db_session.get(Destination,destination.id).enabled is True
    with pytest.raises(TopologyRejected,match="REUSE_EXISTING_STREAM_REQUIRED"):
        prepare_topology(db_session,draft,sample=sample)


def test_reuse_running_stream_original_route_unchanged(db_session,client):
    reference,destination=seed(db_session)
    original=Stream(name="existing fixture stream",connector_id=reference.connector_id,
        source_id=reference.source_id,stream_type=reference.source_type,config_json={"endpoint":"/events"},
        polling_interval=300,enabled=True,status="RUNNING",rate_limit_json={})
    db_session.add(original)
    db_session.flush()
    route=Route(stream_id=original.id,destination_id=destination.id,enabled=True,status="ENABLED")
    db_session.add(route)
    db_session.commit()
    old_route_id=route.id
    sid=original.id
    draft=TopologyDraft(reference=reference,stream=ExistingStream(
        stream_id=sid,updated_at=as_utc(original.updated_at)),routes=(new_route(),))
    plan=prepare_topology(db_session,draft)
    assert plan.stream_create is None
    persist_routes(client,plan,sid)
    assert db_session.execute(select(Stream.id)).all()==[(sid,)]
    db_session.refresh(original)
    assert original.enabled and original.status=="RUNNING" and original.polling_interval==300
    saved=client.get(f"/api/v1/routes/{old_route_id}").json()
    assert saved["enabled"] and saved["status"]=="ENABLED"
    assert sid in get_enabled_stream_ids(db_session)
    assert db_session.scalar(select(Checkpoint).where(Checkpoint.stream_id==sid)) is None
