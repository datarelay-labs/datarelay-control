"""Read-only topology plans over real isolated SQL metadata."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.destinations.models import Destination
from app.routes.models import Route
from app.streams.models import Stream
from app.native_mcp.topology_plan import (
    ExistingDestination, ExistingStream, NewStream, NewSyslogDestination,
    NewWebhookDestination, RouteChoice, TopologyDraft, TopologyRejected,
    prepare_topology,
)
from app.native_mcp.connector_reference import HttpDiscoveryDraft, read_saved_http_reference
from app.native_mcp.discovery_analysis import RecordSelection
from app.native_mcp.discovery_session import fetch_bound_sample, EventCheckpointChoice
from app.http.bounded_probe import ApprovedProbeRoute
from tests.test_native_mcp_connector_reference import isolated_db, NOW, C, S
from tests.test_native_mcp_discovery_analysis import response

T, D, R = Stream.__table__, Destination.__table__, Route.__table__


@pytest.fixture
def catalog(isolated_db):
    for table in (T, D, R):
        table.create(isolated_db.bind)
    isolated_db.execute(D.insert().values(id=20, name="Saved destination", destination_type="WEBHOOK_POST",
        config_json={"url":"https://fixture.invalid","headers":{"Authorization":"fixture-secret"}},
        rate_limit_json={},enabled=True,created_at=NOW,updated_at=NOW))
    isolated_db.commit()
    return isolated_db


def create_stream(db, *, sid=30, source_id=11, connector_id=1, endpoint="/events", config=None):
    db.execute(T.insert().values(id=sid, connector_id=connector_id, source_id=source_id,
        name="saved stream",stream_type="HTTP_API_POLLING",config_json=config if config is not None else
        {"endpoint":endpoint,"method":"GET"},polling_interval=60,enabled=True,status="RUNNING",
        rate_limit_json={},created_at=NOW,updated_at=NOW))
    db.commit()


def sample_for(db, count=12, endpoint="/events"):
    ref=read_saved_http_reference(db,1)
    draft=HttpDiscoveryDraft(reference=ref,endpoint=endpoint)
    with patch("app.native_mcp.discovery_session.run_http_api_test",return_value=response(
            {"items":[{"id":i,"value":"fixture-secret"} for i in range(count)]})):
        return fetch_bound_sample(db,draft,ApprovedProbeRoute("https://fixture.invalid"+endpoint,"127.0.0.1"))


def new_route():
    return RouteChoice(name="raw route",failure_policy="LOG_AND_CONTINUE",
        destination=NewSyslogDestination(name="receiver",destination_type="SYSLOG_TLS",host="receiver.invalid",port=6514))


def saved_route():
    return RouteChoice(name="normalized route",failure_policy="RETRY_AND_BACKOFF",
        destination=ExistingDestination(destination_id=20,updated_at=NOW))


def new_stream(**kwargs):
    return NewStream(name="sample collector",polling_interval=60,
        selection=RecordSelection(event_array_path="$.items",event_root_path="$"),**kwargs)


def draft(db, stream, routes=None):
    return TopologyDraft(reference=read_saved_http_reference(db,1),stream=stream,
                         routes=tuple(routes or (new_route(),saved_route())))


def test_new_stream_one_collection_many_destinations(catalog):
    sample=sample_for(catalog)
    plan=prepare_topology(catalog,draft(catalog,new_stream()),sample=sample)
    assert plan.stream_id is None and len(plan.routes)==2
    stream=plan.stream_create
    assert not stream.enabled and stream.status=="STOPPED" and stream.polling_interval==60
    assert stream.source_id==11 and stream.connector_id==1
    assert stream.config_json["event_array_path"]=="$.items"
    assert stream.config_json["event_root_path"]==""
    assert stream.config_json["union_schema"]["total_events"]==12
    assert "fixture-secret" not in stream.model_dump_json()
    assert plan.routes[0].destination_create.config_json["tls_verify_mode"]=="strict"
    assert not plan.routes[0].destination_create.enabled
    assert plan.routes[1].destination_id==20 and plan.routes[1].destination_create is None
    requests=[r.create_request(99,r.destination_id or 21) for r in plan.routes]
    assert {r.stream_id for r in requests}=={99}
    assert {r.destination_id for r in requests}=={20,21}
    assert all(not r.enabled and r.status=="DISABLED" for r in requests)
    assert catalog.execute(select(T.c.id)).all()==[]
    assert catalog.execute(select(R.c.id)).all()==[]
    assert catalog.execute(select(D.c.id)).all()==[(20,)]


def test_reuse_running_stream_does_not_change_original(catalog):
    create_stream(catalog)
    plan=prepare_topology(catalog,draft(catalog,ExistingStream(stream_id=30,updated_at=NOW)))
    assert plan.stream_id==30 and plan.stream_create is None
    assert all(r.create_request(30,r.destination_id or 21).stream_id==30 for r in plan.routes)
    assert catalog.execute(select(T.c.enabled,T.c.status)).one()==(True,"RUNNING")


@pytest.mark.parametrize("config",[{"endpoint":"/events"},{"endpoint_path":"/events/","http_method":"POST"},
                                  {"endpoint":"https://fixture.invalid/events"},{}])
def test_duplicate_or_ambiguous_collection_rejected(catalog,config):
    create_stream(catalog,config=config)
    with pytest.raises(TopologyRejected,match="REUSE_EXISTING_STREAM_REQUIRED|SOURCE_COLLECTION_REVIEW_REQUIRED"):
        prepare_topology(catalog,draft(catalog,new_stream()),sample=sample_for(catalog))


def test_distinct_endpoint_can_be_planned(catalog):
    create_stream(catalog,endpoint="/other")
    assert prepare_topology(catalog,draft(catalog,new_stream()),sample=sample_for(catalog)).stream_create


@pytest.mark.parametrize("sid,revision",[(99,NOW),(30,NOW+timedelta(seconds=1))])
def test_stale_or_missing_stream_rejected(catalog,sid,revision):
    create_stream(catalog)
    with pytest.raises(TopologyRejected):
        prepare_topology(catalog,draft(catalog,ExistingStream(stream_id=sid,updated_at=revision)))


def test_cross_source_stream_rejected(catalog):
    create_stream(catalog,source_id=21,connector_id=2)
    with pytest.raises(TopologyRejected):
        prepare_topology(catalog,draft(catalog,ExistingStream(stream_id=30,updated_at=NOW)))


def test_stale_destination_rejected(catalog):
    create_stream(catalog)
    route=RouteChoice(name="new route",failure_policy="LOG_AND_CONTINUE",
        destination=ExistingDestination(destination_id=20,updated_at=NOW+timedelta(seconds=1)))
    with pytest.raises(TopologyRejected):
        prepare_topology(catalog,draft(catalog,ExistingStream(stream_id=30,updated_at=NOW),[route]))


def test_existing_route_is_not_duplicated(catalog):
    create_stream(catalog)
    catalog.execute(R.insert().values(id=40,stream_id=30,destination_id=20,enabled=True,
        status="ENABLED",failure_policy="LOG_AND_CONTINUE",formatter_config_json={},rate_limit_json={},
        created_at=NOW,updated_at=NOW))
    catalog.commit()
    with pytest.raises(TopologyRejected,match="REUSE_EXISTING_ROUTE_REQUIRED"):
        prepare_topology(catalog,draft(catalog,ExistingStream(stream_id=30,updated_at=NOW)))


def test_duplicate_destination_and_name_rejected(catalog):
    create_stream(catalog)
    reuse=ExistingStream(stream_id=30,updated_at=NOW)
    same=saved_route().model_copy(update={"name":"other route"})
    with pytest.raises(TopologyRejected,match="DUPLICATE_DESTINATION"):
        prepare_topology(catalog,draft(catalog,reuse,[saved_route(),same]))
    new=new_route().model_copy(update={"destination":NewWebhookDestination(
        name=" saved DESTINATION ",url="https://receiver.invalid")})
    with pytest.raises(TopologyRejected,match="REUSE_EXISTING_DESTINATION_REQUIRED"):
        prepare_topology(catalog,draft(catalog,reuse,[new]))


def test_requires_complete_sample_and_real_vendor_checkpoint(catalog):
    for sample in (None,sample_for(catalog,count=3)):
        with pytest.raises(TopologyRejected):
            prepare_topology(catalog,draft(catalog,new_stream()),sample=sample)
    choice=EventCheckpointChoice(field_path="$.id",strategy="cursor",request_parameter="since",
                                 vendor_ordering_confirmed=True)
    with pytest.raises(TopologyRejected,match="VENDOR_INCREMENTAL_TEST_REQUIRED"):
        prepare_topology(catalog,draft(catalog,new_stream(checkpoint=choice)),sample=sample_for(catalog))


@pytest.mark.parametrize("url",["http://receiver.invalid","https://user:pw@receiver.invalid/",
                                "https://receiver.invalid?a=1","https://receiver.invalid/#x"])
def test_webhook_no_credential_or_override(url):
    with pytest.raises(ValueError):
        NewWebhookDestination(name="receiver",url=url)


def test_destination_product_validation_and_strict_schema(catalog):
    create_stream(catalog)
    reuse=ExistingStream(stream_id=30,updated_at=NOW)
    bad=new_route().model_copy(update={"destination":NewSyslogDestination(
        name="bad host",destination_type="SYSLOG_TCP",host="bad host",port=514)})
    with pytest.raises(TopologyRejected):
        prepare_topology(catalog,draft(catalog,reuse,[bad]))
    with pytest.raises(ValueError):
        NewStream(name="x",polling_interval=0,selection=RecordSelection(
            event_array_path="$",event_root_path="$"))
    with pytest.raises(ValueError):
        NewSyslogDestination(name="x",destination_type="SYSLOG_TLS",host="x",port=514,enabled=True)


def test_conflicting_legacy_endpoint_fields_require_review(catalog):
    create_stream(catalog,config={"endpoint":"/other","endpoint_path":"/events"})
    with pytest.raises(TopologyRejected,match="SOURCE_COLLECTION_REVIEW_REQUIRED"):
        prepare_topology(catalog,draft(catalog,new_stream()),sample=sample_for(catalog))


def test_plan_revalidates_constructed_models(catalog):
    sample=sample_for(catalog)
    bad=new_stream().model_copy(update={"polling_interval":0})
    with pytest.raises(TopologyRejected):
        prepare_topology(catalog,draft(catalog,bad),sample=sample)
    bad_route=new_route().model_copy(update={"destination":new_route().destination.model_copy(
        update={"port":0})})
    with pytest.raises(TopologyRejected):
        prepare_topology(catalog,draft(catalog,new_stream(),[bad_route]),sample=sample)


def test_json_contract_roundtrip(catalog):
    sample=sample_for(catalog)
    original=draft(catalog,new_stream())
    parsed=TopologyDraft.model_validate_json(original.model_dump_json())
    assert parsed==original
    assert prepare_topology(catalog,parsed,sample=sample).stream_create
