"""Opt-in public fake-data onboarding, no production policy or external writes.

The AI client gathers Reach and Link observations independently. This
test consumes only the typed metadata receipt; it does not authenticate
to either product, forward credentials, or promote external evidence.
A fixed, independently selected public fixture is allowed only in this
disposable signed-login test. No recurring external network profile.
"""
import asyncio
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import socket

import pytest
from sqlalchemy import select

from app.checkpoints.models import Checkpoint
from app.connectors.source_reference import SavedHttpConnectorReference
from app.http.bounded_probe import ApprovedProbeRoute
from app.native_mcp.cross_product import HttpOnboardingCandidate
from app.native_mcp.deployment_preflight import DeploymentReference
from app.native_mcp.discovery_analysis import RecordSelection
from app.native_mcp.effect_host import LocalEffectHost
from app.native_mcp.product_authority import ProductAuthority
from app.native_mcp.topology_plan import NewStream,NewSyslogDestination,TopologyDraft
from app.native_mcp.topology_update import TopologyUpdateDraft,StreamEdit,RouteEdit
from app.native_mcp.test_delivery import OwnedFixtureReceiver,TestDeliveryDraft as DeliveryDraft,receive_owned_syslog_packets
from app.native_mcp.transform_plan import TransformDraft,RouteTransformEdit
from app.routes.schemas import RouteUpdate
from app.routes.service import stage_route_update
from app.streams.models import Stream
from tests.conftest import db_session,reset_db,db_engine,test_db_url,project_root
from tests.test_native_mcp_topology_plan import new_route
from tools.native_mcp_probe.test_product_effects import login

BASE="https://jsonplaceholder.typicode.com"
TARGET=BASE+"/posts"


@pytest.mark.skipif(not os.environ.get("GDC_MCP_LIVE_HANDOFF_RECEIPT"),
                    reason="explicit public fake-data fixture opt-in required")
def test_real_public_handoff_run_once(login,monkeypatch):
    factory,authenticate=login
    request=authenticate()
    candidate=HttpOnboardingCandidate.model_validate_json(
        Path(os.environ["GDC_MCP_LIVE_HANDOFF_RECEIPT"]).read_text())
    assert candidate.connector.base_url==BASE and candidate.endpoint=="/posts"
    assert candidate.documentation is not None and candidate.documentation.request_url==TARGET
    assert candidate.connectivity is not None and candidate.connectivity.target_url==TARGET
    assert candidate.connectivity.http_status==200 and candidate.connectivity.records==100
    # Explicit fixed public development fixture decision, independently
    # resolved and validated. Never derive route authority from Link hints.
    addresses=sorted({r[4][0] for r in socket.getaddrinfo(
        "jsonplaceholder.typicode.com",443,socket.AF_INET,socket.SOCK_STREAM)})
    assert addresses and all(ipaddress.ip_address(a).is_global for a in addresses)
    pinned=ApprovedProbeRoute(TARGET,addresses[0],timeout_seconds=8)
    from app.config import settings
    from app.runners import stream_runner_db
    monkeypatch.setattr(settings,"APP_ENV","test")
    monkeypatch.setattr(settings,"GDC_MCP_SCHEDULED_NETWORK",{})
    monkeypatch.setattr(stream_runner_db,"SessionLocal",factory)
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1",0))
        binding=OwnedFixtureReceiver("SYSLOG_UDP",receiver.getsockname()[1])
        async def current_request():
            return request
        def approved_route(kind,draft,req):
            assert kind in {"source.discover","source.runtime_probe_run_once","run_once"}
            if kind=="source.discover":
                assert draft.endpoint=="/posts"
            return pinned
        host=LocalEffectHost(ProductAuthority(factory),request,request_provider=current_request,
            probe_route_provider=approved_route,receiver_provider=lambda draft,req:(binding,receiver))
        async def call(name,args=None):
            result=await host.server.call_tool(name,args or {})
            assert not result.is_error,(name,result)
            return result.structured_content
        async def review_effect(review_name,execute_name,args,extra=None):
            review=await call(review_name,args)
            display=await asyncio.to_thread(host.review_for_human,request)
            assert display["review_fingerprint"]==review["review_fingerprint"]
            status=await asyncio.to_thread(host.decide,request,review_id=display["review_id"],
                fingerprint=display["review_fingerprint"],approve=True)
            return await call(execute_name,args|(extra(status) if extra else {}))
        def correlation(status):
            return {"review":{"review_fingerprint":status["review_fingerprint"]}}
        async def journey():
            plan=await call("plan_cross_product_http_onboarding",{"candidate":candidate.model_dump(mode="json")})
            assert plan["documentation_hint"]=="TARGET_MATCH"
            assert plan["connectivity_hint"]=="REPORTED_HTTP_SUCCESS"
            assert not plan["external_evidence_verified"] and not plan["network_tested"]
            assert not plan["deploy_ready"] and not plan["product_approval_verified"]
            created=await review_effect("review_http_connector","create_http_connector",
                {"draft":candidate.connector.model_dump(mode="json")})
            ref=SavedHttpConnectorReference.model_validate(created)
            discovery=await review_effect("review_http_source_discovery","discover_http_source",
                {"draft":{"reference":created,"endpoint":"/posts"}})
            assert any(a["path"]=="$" and a["count"]==100 for a in discovery["record_paths"])
            # Compare semantic JSON content to an independent Link GET, not
            # the preview's reformatted raw_body or its claimed wire hash.
            content_sha256=os.environ.get("GDC_MCP_HANDOFF_CONTENT_SHA256")
            if content_sha256 is not None:
                from app.native_mcp.discovery_analysis import _bounded_payload
                records=_bounded_payload(host.session._sample._result)
                canonical=json.dumps(records,sort_keys=True,separators=(",",":"),
                    ensure_ascii=True,allow_nan=False).encode("ascii")
                assert hashlib.sha256(canonical).hexdigest()==content_sha256

            selection=RecordSelection(event_array_path="$",event_root_path="$")
            selected=await call("select_discovered_records",{"reference":created,
                "selection":selection.model_dump(mode="json")})
            assert selected["available_records"]==100 and selected["total_events"]==20
            assert selected["sample_capped"] and selected["field_counts_complete"]
            assert {f["field_path"] for f in selected["fields"]}=={"$.id","$.userId","$.title","$.body"}
            stream=NewStream(name="public fake-data collection",polling_interval=60,selection=selection)
            dest=NewSyslogDestination(name="handoff private receiver",destination_type="SYSLOG_UDP",
                host="127.0.0.1",port=binding.port,timeout_seconds=1)
            topology=TopologyDraft(reference=ref,stream=stream,
                routes=(new_route().model_copy(update={"destination":dest}),))
            saved=await review_effect("review_disabled_topology","apply_disabled_topology",
                {"draft":topology.model_dump(mode="json")})
            sid=saved["stream_id"]
            rid=saved["routes"][0]["route_id"]
            async def current_ref():
                value=await call("get_saved_deployment_reference",{"selection":{
                    "stream_id":sid,"selected_route_ids":[rid]}})
                return DeploymentReference.model_validate_json(json.dumps(value))
            deployment=await current_ref()
            transform=TransformDraft(reference=ref,stream_id=sid,stream_updated_at=deployment.stream_updated_at,
                revision=deployment.transform,global_mapping={"event_id":"$.id","user_id":"$.userId",
                    "title":"$.title"},
                routes=tuple(RouteTransformEdit(route_id=r.route_id,route_updated_at=r.route_updated_at,
                    revision=r.transform) for r in deployment.routes))
            await review_effect("review_transform_configuration","configure_transform",
                {"draft":transform.model_dump(mode="json")})
            deployment=await current_ref()
            route=deployment.routes[0]
            enable=TopologyUpdateDraft(reference=ref,
                stream=StreamEdit(stream_id=sid,updated_at=deployment.stream_updated_at),
                routes=(RouteEdit(route_id=rid,updated_at=route.route_updated_at,
                    destination_id=route.destination_id,destination_updated_at=route.destination_updated_at,
                    destination_enabled=True),))
            await review_effect("review_topology_update","update_disabled_topology",
                {"draft":enable.model_dump(mode="json")},correlation)
            deployment=await current_ref()
            route=deployment.routes[0]
            delivery=DeliveryDraft(destination_id=route.destination_id,
                destination_updated_at=route.destination_updated_at,count=3)
            sent=await review_effect("review_destination_test_delivery","test_destination_delivery",
                {"draft":delivery.model_dump(mode="json")})
            assert sent["receiver_confirmed"]
            # Ordinary private product Route activation; no Stream start or
            # recurring policy. No MCP Deploy authority is claimed.
            with factory.begin() as db:
                assert not db.get(Stream,sid).enabled
                assert db.scalar(select(Checkpoint.id).where(Checkpoint.stream_id==sid)) is None
                stage_route_update(db,rid,RouteUpdate(expected_updated_at=route.route_updated_at,enabled=True),request)
            deployment=await current_ref()
            args={"reference":deployment.model_dump(mode="json"),"operation":"run_once"}
            observed=await review_effect("review_runtime_source_probe","test_reviewed_runtime_source",
                args,correlation)
            assert observed["record_count"]==100
            review=await call("review_saved_deployment",args|{"checkpoint":None})
            assert set(review["blockers"])=={"EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED","RUN_NOW_DISPATCH_ADMISSION_UNVERIFIED"}
            display=await asyncio.to_thread(host.review_for_human,request)
            status=await asyncio.to_thread(host.decide,request,review_id=display["review_id"],
                fingerprint=display["review_fingerprint"],approve=True)
            op={"operation_id":status["operation_id"],"review_fingerprint":status["review_fingerprint"]}
            run_args={"reference":deployment.model_dump(mode="json"),"operation":op,"checkpoint":None}
            outcome=await call("run_reviewed_stream_once",run_args)
            assert outcome["state"]=="RUNTIME_COMPLETED" and outcome["checkpoint_updated"]
            assert outcome["delivered_events"]==100 and outcome["failed_events"]==0
            assert not outcome["receiver_confirmed"]
            events=[json.loads(p[p.index(b"{"):]) for p in receive_owned_syslog_packets(binding,receiver,100)]
            assert {e["event_id"] for e in events}==set(range(1,101))
            # Basic Mapping deliberately passes through unmapped fields
            # under the existing product default. Check exact mapped values
            # and the unchanged body against the independently fetched sample.
            from app.native_mcp.discovery_analysis import _bounded_payload
            raw_by_id={r["id"]:r for r in _bounded_payload(host.session._sample._result)}
            assert all(e["user_id"]==raw_by_id[e["event_id"]]["userId"]
                and e["title"]==raw_by_id[e["event_id"]]["title"]
                and e["body"]==raw_by_id[e["event_id"]]["body"] for e in events)
            assert await call("get_manual_run_outcome",{"stream_id":sid,"operation":op})==outcome
            with factory() as db:
                assert not db.get(Stream,sid).enabled
                assert db.scalar(select(Checkpoint.id).where(Checkpoint.stream_id==sid)) is not None
            print(json.dumps({"public_api_records":100,"discovery_sample_records":20,
                "synthetic_received":3,"runtime_received":len(events),"checkpoint_updated":True,
                "stream_enabled":False,"run_id":outcome["run_id"]}))
        try:
            asyncio.run(journey())
        finally:
            host.close()
