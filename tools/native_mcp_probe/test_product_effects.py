"""Minimum actual product-provider smoke; isolated signed login and private DB."""
import asyncio
import json
import threading
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver import MCPServer
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from app.audit.models import AuditLog
from app.auth.login_throttle import reset_login_throttle_for_tests
from app.auth.security import get_password_hash
from app.config import settings
from app.config_concurrency import as_utc
from app.connectors.models import Connector
from app.http.bounded_probe import ApprovedProbeRoute
from app.main import app
from app.native_mcp.configuration_tools import register_product_effect_tools
from app.native_mcp.connector_plan import HttpConnectorDraft
from app.native_mcp.connector_reference import HttpDiscoveryDraft
from app.native_mcp.deployment_preflight import DeploymentSelection, read_deployment_reference
from app.native_mcp.product_authority import ProductAuthority
from app.native_mcp.product_effects import ProductEffectSession
from app.native_mcp.topology_plan import TopologyDraft, TopologyRejected, NewSyslogDestination
from app.native_mcp.topology_update import StreamEdit, TopologyUpdateDraft, RouteEdit
from app.native_mcp.test_delivery import OwnedFixtureReceiver, TestDeliveryDraft as DeliveryDraft
from app.checkpoints.models import Checkpoint
from app.native_mcp import transform_plan as tp, governance_plan as gp
from app.native_mcp.revision_rollback import RollbackDraft
from app.platform_admin.models import PlatformUser, PlatformConfigVersion
from app.streams.models import Stream
from app.routes.models import Route
from tests.test_native_mcp_topology_plan import new_stream, new_route
from tests.test_platform_user_totp_mfa import PASSWORD
from tests.conftest import db_session, reset_db, db_engine, test_db_url, project_root, _guard_destructive_db_ops


@pytest.fixture
def login(db_session, monkeypatch, test_db_url):
    _guard_destructive_db_ops(test_db_url)
    monkeypatch.setattr(settings, "REQUIRE_AUTH", True)
    monkeypatch.setattr(settings, "AUTH_DEV_HEADER_TRUST", False)
    for name in ("GDC_PROTECTION_ENABLED", "GDC_CLASSIFICATION_ENABLED", "GDC_SENSITIVE_DETECTION_ENABLED"):
        monkeypatch.setattr(settings, name, True)
    reset_login_throttle_for_tests()
    for role in ("ADMINISTRATOR", "VIEWER"):
        db_session.add(PlatformUser(username="effect-" + role.lower(),
            password_hash=get_password_hash(PASSWORD), role=role, status="ACTIVE", token_version=1))
    db_session.commit()
    factory = sessionmaker(bind=db_session.get_bind(), autoflush=False)
    client = TestClient(app)
    def authenticate(role="ADMINISTRATOR"):
        response = client.post(settings.API_PREFIX + "/auth/login",
            json={"username": "effect-" + role.lower(), "password": PASSWORD})
        assert response.status_code == 200
        token = response.json()["access_token"]
        return Request({"type":"http", "method":"POST", "path":"/trusted-fixture",
                        "headers":[(b"authorization", ("Bearer " + token).encode())]})
    try:
        yield factory, authenticate
    finally:
        client.close()
        reset_login_throttle_for_tests()


def apply(session, kind, draft, request, **kwargs):
    review = session.prepare(kind, draft, request=request, **kwargs)
    with pytest.raises(TopologyRejected, match="EXPLICIT_APPROVAL_REQUIRED"):
        session.execute(kind, draft, review.fingerprint, request=request)
    session.approve(kind, draft, review.fingerprint, request=request, explicitly_approved=True)
    result = session.execute(kind, draft, review.fingerprint, request=request)
    with pytest.raises(TopologyRejected, match="PRODUCT_REVIEW_UNAVAILABLE_OR_CHANGED"):
        session.execute(kind, draft, review.fingerprint, request=request)
    return result


@pytest.mark.parametrize("scheduled,incremental,credential_tcp", [(False,False,False),(True,False,False),(True,True,False),(True,False,True)], ids=["run-once","scheduled","cursor","credential-tcp"])
def test_real_login_provider_connector_discovery_topology(login, monkeypatch, scheduled, incremental, credential_tcp):
    factory, authenticate = login
    request = authenticate()
    session = ProductEffectSession(ProductAuthority(factory), request)
    received = []
    payload_start = 1 if incremental else 0
    ignore_cursor = False
    source_unavailable = False
    credential="fixture-test-only-bearer-20261216"
    credential_matches=[]
    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            received.append(self.path)
            if credential_tcp:
                valid=self.headers.get("Authorization")=="Bearer "+credential
                credential_matches.append(valid)
                if not valid:
                    self.send_response(401)
                    self.send_header("Content-Length","0")
                    self.end_headers()
                    return
            if source_unavailable:
                self.send_response(503)
                self.send_header("Content-Length","0")
                self.end_headers()
                return
            from urllib.parse import urlsplit,parse_qs
            after=int(parse_qs(urlsplit(self.path).query).get("after",["0"])[0])
            body = json.dumps({"items":[{"id":i, "email":"fixture@example.invalid"} for i in range(payload_start,payload_start+12)
                if not incremental or ignore_cursor or i>after]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1",0), Fixture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    receiver=socket.socket(socket.AF_INET,socket.SOCK_STREAM if credential_tcp else socket.SOCK_DGRAM)
    if credential_tcp:
        receiver.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
    receiver.bind(("127.0.0.1",0))
    if credential_tcp:
        receiver.listen(4)
    dtype="SYSLOG_TCP" if credential_tcp else "SYSLOG_UDP"
    binding=OwnedFixtureReceiver(dtype,receiver.getsockname()[1])
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        if credential_tcp:
            # An existing credential-bearing Source is created via the
            # ordinary product service, using a synthetic fixture secret.
            from app.connectors.router import create_connector
            from app.connectors.schemas import ConnectorCreate
            from app.connectors.source_reference import read_saved_http_reference
            with factory() as db:
                saved=asyncio.run(create_connector(ConnectorCreate(name="existing credential fixture",
                    base_url=base,auth_type="bearer",bearer_token=credential,status="STOPPED",
                    verify_ssl=True,auth_health_check_interval="disabled"),request,db))
                reference=read_saved_http_reference(db,saved.id)
            assert credential not in reference.model_dump_json()
        else:
            draft = HttpConnectorDraft(name="provider connector",base_url=base)
            reference = apply(session, "connector.create", draft, request)
        discovery = HttpDiscoveryDraft(reference=reference,endpoint="/events")
        candidates = apply(session, "source.discover", discovery, request,
            approved_probe_route=ApprovedProbeRoute(base+"/events", "127.0.0.1"))
        assert received == ["/events"] and candidates.record_paths
        stream_draft = new_stream()
        if incremental:
            from app.native_mcp.discovery_session import EventCheckpointChoice
            from app.native_mcp.vendor_cursor import CursorProbeDraft
            checkpoint_choice=EventCheckpointChoice(field_path="$.id",strategy="cursor",
                request_parameter="after",vendor_ordering_confirmed=True)
            stream_draft=new_stream(checkpoint=checkpoint_choice)
            draft_probe=CursorProbeDraft(reference=reference,selection=stream_draft.selection,
                choice=checkpoint_choice)
            route_probe=ApprovedProbeRoute(base+"/events","127.0.0.1")
            # Candidate selection alone is not vendor semantics proof.
            unverified=TopologyDraft(reference=reference,stream=stream_draft,routes=(new_route(),))
            with pytest.raises(TopologyRejected,match="VENDOR_INCREMENTAL_TEST_REQUIRED"):
                session.prepare("topology.create",unverified,request=request)
            ignore_cursor=True
            bad=session.prepare("source.cursor_probe",draft_probe,request=request,
                approved_probe_route=route_probe)
            session.approve("source.cursor_probe",draft_probe,bad.fingerprint,request=request,explicitly_approved=True)
            with pytest.raises(TopologyRejected,match="VENDOR_CURSOR_SUFFIX_MISMATCH"):
                session.execute("source.cursor_probe",draft_probe,bad.fingerprint,request=request)
            ignore_cursor=False
            verified=apply(session,"source.cursor_probe",draft_probe,request,approved_probe_route=route_probe)
            assert verified.vendor_request_tested and verified.record_count==12 and verified.suffix_count==6
            assert received==["/events","/events?after=0","/events?after=6","/events?after=0","/events?after=6"]
        selected = session.select_records(reference, stream_draft.selection, request=request)
        assert selected.total_events == 12 and "fixture@example.invalid" not in selected.model_dump_json()
        destination=NewSyslogDestination(name="provider receiver",destination_type=dtype,
            host="127.0.0.1",port=receiver.getsockname()[1],timeout_seconds=1)
        topology = TopologyDraft(reference=reference, stream=stream_draft,
            routes=(new_route().model_copy(update={"destination":destination}),))
        receipt = apply(session, "topology.create", topology, request)
        with factory() as db:
            row = db.get(Stream, receipt.stream_id)
            assert not row.enabled and row.status == "STOPPED"
            if incremental:
                assert row.config_json["incremental_fetch"]["cursor_semantics"]=="exclusive_numeric"
                assert row.config_json["params"]=={"after":"{{checkpoint.next_cursor}}"}
                assert db.scalar(select(Checkpoint.id).where(Checkpoint.stream_id==row.id)) is None
            assert not db.get(Route,receipt.routes[0].route_id).enabled
            assert set(db.scalars(select(AuditLog.actor_username))) == {"effect-administrator"}
        with factory() as db:
            ref=read_deployment_reference(db,DeploymentSelection(stream_id=receipt.stream_id,
                selected_route_ids=(receipt.routes[0].route_id,)))
        transform=tp.TransformDraft(reference=reference,stream_id=ref.stream_id,
            stream_updated_at=ref.stream_updated_at,revision=ref.transform,
            global_mapping={"event_id":"$.id","email":"$.email"},
            routes=tuple(tp.RouteTransformEdit(route_id=r.route_id,route_updated_at=r.route_updated_at,
                revision=r.transform) for r in ref.routes))
        transformed=apply(session,"transform.configure",transform,request)
        with factory() as db:
            ref=read_deployment_reference(db,DeploymentSelection(stream_id=ref.stream_id,
                selected_route_ids=(receipt.routes[0].route_id,)))
        governance=gp.GovernanceDraft(reference=reference,stream_id=ref.stream_id,
            stream_updated_at=ref.stream_updated_at,transform=transformed.revision,
            inventory=ref.rules,create=gp.RuleCreates(protection=(
                gp.ProtectionChoice(field_path="$.email",sensitivity_class="pii",protection_mode="full_mask"),)),
            routes=tuple(gp.RouteGovernance(route_id=r.route_id,route_updated_at=r.route_updated_at,
                transform=r.transform,inventory=r.rules) for r in ref.routes))
        governed=apply(session,"governance.create",governance,request)
        assert governed.persisted and len(governed.created)==1
        with factory() as db:
            ref=read_deployment_reference(db,DeploymentSelection(stream_id=ref.stream_id,
                selected_route_ids=(receipt.routes[0].route_id,)))
        route=ref.routes[0]
        enable=TopologyUpdateDraft(reference=reference,
            stream=StreamEdit(stream_id=ref.stream_id,updated_at=ref.stream_updated_at),
            routes=(RouteEdit(route_id=route.route_id,updated_at=route.route_updated_at,
                destination_id=route.destination_id,destination_updated_at=route.destination_updated_at,
                destination_enabled=True),))
        assert apply(session,"topology.update",enable,request).persisted
        with factory() as db:
            ref=read_deployment_reference(db,DeploymentSelection(stream_id=ref.stream_id,
                selected_route_ids=(route.route_id,)))
        route=ref.routes[0]
        before=session.prepare("deploy",ref,request=request)
        assert "DESTINATION_RECEIPT_UNVERIFIED" in before.blockers
        session.discard_review(request=request)
        delivery=DeliveryDraft(destination_id=route.destination_id,
            destination_updated_at=route.destination_updated_at,count=3)
        sent=apply(session,"fixture.test_delivery",delivery,request,
            fixture_receiver=binding,
            fixture_receiver_socket=receiver)
        assert sent.receiver_confirmed and sent.send_status=="ADAPTER_COMPLETED"
        proof=apply(session,"source.runtime_probe",ref,request,
            approved_probe_route=ApprovedProbeRoute(base+"/events","127.0.0.1"))
        assert proof.request_observed and proof.sync_position_verified and proof.record_count==12
        deployment=session.prepare("deploy",ref,request=request)
        assert deployment.evidence.runtime_source_probe_verified
        assert deployment.evidence.sync_position_verified
        assert deployment.evidence.receiver_confirmed_destination_ids==(route.destination_id,)
        assert not {"DESTINATION_RECEIPT_UNVERIFIED","RUNTIME_SOURCE_REQUEST_UNVERIFIED",
                    "SYNC_POSITION_UNVERIFIED"} & set(deployment.blockers)
        assert "RUNTIME_EGRESS_AUTHORITY_UNVERIFIED" in deployment.blockers
        with pytest.raises(TopologyRejected,match="DEPLOYMENT_EVIDENCE_INCOMPLETE"):
            session.approve("deploy",ref,deployment.review.fingerprint,request=request,
                explicitly_approved=True,operation_id="c986ed64-99a0-4c8a-b68e-b779f69699d9")
        session.discard_review(request=request)
        with factory() as db:
            assert not db.get(Stream,ref.stream_id).enabled
            assert db.scalar(select(Checkpoint.id).where(Checkpoint.stream_id==ref.stream_id)) is None
        assert received == (["/events","/events?after=0","/events?after=6","/events?after=0",
            "/events?after=6","/events?after=0"] if incremental else ["/events","/events"])

        # Actual locked recheck of the observation-bound review. A change
        # to the observed sync position invalidates it, without network I/O.
        from app.native_mcp.deployment_action_review import recheck_locked_deployment_action
        from app.native_mcp.runtime_source_probe import verify_runtime_source_probe
        with factory.begin() as db:
            checked=recheck_locked_deployment_action(db,factory,ref,session._sample,
                request=request,previous=deployment)
            assert checked.review.fingerprint==deployment.review.fingerprint
        with factory() as db:
            db.add(Checkpoint(stream_id=ref.stream_id,checkpoint_type="CUSTOM_FIELD",
                checkpoint_value_json={"last_success_event":{"id":99}}))
            db.flush()
            with pytest.raises(TopologyRejected,match="CONTEXT_CHANGED|INITIAL_POSITION_REQUIRED"):
                verify_runtime_source_probe(db,ref,session._sample,proof)
            db.rollback()
        if scheduled:
            from dataclasses import asdict
            from app.config import settings
            from app.scheduler import context_cache
            from app.scheduler.scheduler import Scheduler
            from app.runners import stream_runner_db
            from app.runtime.scheduled_network import ScheduledNetworkRejected
            pinned=ApprovedProbeRoute(base+"/events","127.0.0.1")
            policy={str(ref.stream_id):{"connector_id":ref.reference.connector_id,
                "source_id":ref.reference.source_id,"source":asdict(pinned),
                "routes":[{"route_id":route.route_id,"destination_id":route.destination_id,
                    "port":receiver.getsockname()[1]}]}}
            if incremental:
                policy[str(ref.stream_id)]["cursor"]={"field_path":"$.id","parameter":"after"}
            if credential_tcp:
                policy[str(ref.stream_id)]["credential"]={"source_updated_at":reference.source_updated_at.isoformat(),
                    "auth_type":"BEARER"}
                policy[str(ref.stream_id)]["routes"][0]["destination_type"]="SYSLOG_TCP"
            # Only the isolated test process has this policy; never change
            # server settings on the development or production service.
            monkeypatch.setattr(settings,"APP_ENV","test")
            monkeypatch.setattr(settings,"GDC_MCP_SCHEDULED_NETWORK",policy)
            reviewed=session.prepare("deploy",ref,request=request)
            assert set(reviewed.blockers)=={"EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED"}
            op="f7667ef4-72e3-4fb1-a179-702217bdc777"
            session.approve("deploy",ref,reviewed.review.fingerprint,request=request,
                explicitly_approved=True,operation_id=op)
            result=session.execute("deploy",ref,reviewed.review.fingerprint,request=request,operation_id=op)
            assert result.catalog_committed and not result.runtime_delivery_confirmed
            assert session.read_deploy(ref,op,reviewed.review.fingerprint,request=request)==result
            with factory() as db:
                row=db.get(Stream,ref.stream_id)
                assert row.enabled and row.mcp_scheduled_network_digest==reviewed._scheduled_network_digest
            session.close()
            # Scheduler's real context loader and Runtime, with no retained
            # ProductEffectSession or MCP credential.
            monkeypatch.setattr(stream_runner_db,"SessionLocal",factory)
            context_cache.reset_context_cache_for_tests()
            for cycle in range(2):
                payload_start=cycle*12+(1 if incremental else 0)
                scheduler=Scheduler(streams_provider=lambda: [])
                result=scheduler.run_stream_by_id(ref.stream_id)
                assert result["checkpoint_updated"] and result["transaction_committed"]
                from app.native_mcp.test_delivery import receive_owned_syslog_packets
                packets=[json.loads(packet[packet.index(b"{"):]) for packet in
                    receive_owned_syslog_packets(binding,receiver,12)]
                assert {e["event_id"] for e in packets}==set(range(payload_start,payload_start+12))
                assert all(e["email"]!="fixture@example.invalid" for e in packets)
                if incremental:
                    with factory() as db:
                        cp=db.scalar(select(Checkpoint).where(Checkpoint.stream_id==ref.stream_id))
                        assert cp.checkpoint_value_json["next_cursor"]==payload_start+11
            expected_requests=(["/events","/events?after=0","/events?after=6","/events?after=0",
                "/events?after=6","/events?after=0","/events?after=0","/events?after=12"]
                if incremental else ["/events"]*4)
            assert received==expected_requests
            if incremental:
                # Upstream ignores the already delivered cursor. Reject
                # before delivery and leave the durable position unchanged.
                with factory() as db:
                    cp=db.scalar(select(Checkpoint).where(Checkpoint.stream_id==ref.stream_id))
                    before_failure=(cp.id,cp.updated_at,cp.checkpoint_value_json)
                ignore_cursor=True
                from app.runtime.numeric_cursor import NumericCursorRejected
                with pytest.raises(NumericCursorRejected):
                    Scheduler(streams_provider=lambda: []).run_stream_by_id(ref.stream_id)
                expected_requests.append("/events?after=24")
                with factory() as db:
                    cp=db.scalar(select(Checkpoint).where(Checkpoint.stream_id==ref.stream_id))
                    assert cp.checkpoint_value_json["next_cursor"]==24
                    assert (cp.id,cp.updated_at,cp.checkpoint_value_json)==before_failure
                # The rejected batch must not have sent even one packet.
                receiver.settimeout(0.2)
                with pytest.raises(socket.timeout):
                    receiver.recvfrom(16384)
                # Restore the upstream contract, not the saved checkpoint.
                # A fresh scheduler resumes from the last delivered cursor.
                ignore_cursor=False
                payload_start=25
                recovered=Scheduler(streams_provider=lambda: []).run_stream_by_id(ref.stream_id)
                expected_requests.append("/events?after=24")
                assert recovered["checkpoint_updated"] and recovered["transaction_committed"]
                packets=[json.loads(packet[packet.index(b"{"):]) for packet in
                    receive_owned_syslog_packets(binding,receiver,12)]
                assert {e["event_id"] for e in packets}==set(range(25,37))
                assert all(e["email"]!="fixture@example.invalid" for e in packets)
                with factory() as db:
                    cp=db.scalar(select(Checkpoint).where(Checkpoint.stream_id==ref.stream_id))
                    assert cp.id==before_failure[0]
                    assert cp.checkpoint_value_json["next_cursor"]==36
                assert received==expected_requests
            if credential_tcp:
                assert credential_matches==[True]*4
                # Independent authenticated MCP read host; no effect providers,
                # no original deployment session or new network authority.
                from app.native_mcp.effect_host import LocalEffectHost
                from app.runtime.errors import SourceFetchError
                async def current_request():
                    return request
                def diagnostics():
                    host=LocalEffectHost(ProductAuthority(factory),request,request_provider=current_request)
                    async def read():
                        result=await host.server.call_tool("get_stream_runtime_logs",{"query":{
                            "stream_id":ref.stream_id,"window":"1h","limit":50}})
                        assert not result.is_error
                        data=result.structured_content
                        assert credential not in json.dumps(data)
                        assert "fixture@example.invalid" not in json.dumps(data)
                        assert all("message" not in row and "payload_sample" not in row for row in data["logs"])
                        return data["logs"]
                    try:
                        return asyncio.run(read())
                    finally:
                        host.close()
                def position():
                    with factory() as db:
                        cp=db.scalar(select(Checkpoint).where(Checkpoint.stream_id==ref.stream_id))
                        return cp.id,cp.updated_at,cp.checkpoint_type,cp.checkpoint_value_json
                before_failure=position()
                previous_ids={r["id"] for r in diagnostics()}
                payload_start=24
                source_unavailable=True
                with pytest.raises(SourceFetchError):
                    Scheduler(streams_provider=lambda: []).run_stream_by_id(ref.stream_id)
                expected_requests.append("/events")
                assert position()==before_failure
                receiver.settimeout(0.2)
                with pytest.raises(socket.timeout):
                    receiver.accept()
                source_errors=[r for r in diagnostics() if r["id"] not in previous_ids]
                assert any(r["stage"]=="run_failed" and r["status"]=="FAILED"
                    and r["error_code"]=="SOURCE_FETCH_FAILED" for r in source_errors)
                source_unavailable=False
                recovered=Scheduler(streams_provider=lambda: []).run_stream_by_id(ref.stream_id)
                expected_requests.append("/events")
                assert recovered["checkpoint_updated"] and recovered["transaction_committed"]
                packets=[json.loads(packet[packet.index(b"{"):]) for packet in
                    receive_owned_syslog_packets(binding,receiver,12)]
                assert {e["event_id"] for e in packets}==set(range(24,36))
                assert all(e["email"]!="fixture@example.invalid" for e in packets)
                # Actual refused TCP connect: reserve the same owned port but
                # do not listen. Restore the listener at the same address;
                # no topology, credential or egress-policy edit is needed.
                before_failure=position()
                previous_ids={r["id"] for r in diagnostics()}
                port=receiver.getsockname()[1]
                receiver.close()
                receiver=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
                receiver.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
                receiver.bind(("127.0.0.1",port))
                payload_start=36
                failed=Scheduler(streams_provider=lambda: []).run_stream_by_id(ref.stream_id)
                expected_requests.append("/events")
                assert failed["transaction_committed"] and not failed["checkpoint_updated"]
                assert failed["route_delivery_failure_count"]>0 and failed["delivered_batch_event_count"]==0
                assert position()==before_failure
                dest_errors=[r for r in diagnostics() if r["id"] not in previous_ids]
                assert any(r["stage"]=="route_send_failed" and r["status"]=="FAILED"
                    and r["route_id"]==route.route_id and r["destination_id"]==route.destination_id
                    for r in dest_errors)
                receiver.listen(4)
                recovered=Scheduler(streams_provider=lambda: []).run_stream_by_id(ref.stream_id)
                expected_requests.append("/events")
                assert recovered["checkpoint_updated"] and recovered["transaction_committed"]
                packets=[json.loads(packet[packet.index(b"{"):]) for packet in
                    receive_owned_syslog_packets(binding,receiver,12)]
                assert {e["event_id"] for e in packets}==set(range(36,48))
                assert all(e["email"]!="fixture@example.invalid" for e in packets)
                assert credential_matches==[True]*8 and received==expected_requests
                assert position()[0]==before_failure[0] and position()!=before_failure
                # Revision drift invalidates the existing credential binding,
                # without mutating the credential itself or issuing a request.
                from app.sources.models import Source
                from datetime import timedelta
                with factory.begin() as db:
                    row=db.get(Source,reference.source_id)
                    row.updated_at=as_utc(row.updated_at)+timedelta(seconds=1)
                with pytest.raises(ScheduledNetworkRejected):
                    Scheduler(streams_provider=lambda: []).run_stream_by_id(ref.stream_id)
                assert received==expected_requests
            monkeypatch.setattr(settings,"GDC_MCP_SCHEDULED_NETWORK",{})
            with pytest.raises(ScheduledNetworkRejected):
                Scheduler(streams_provider=lambda: []).run_stream_by_id(ref.stream_id)
            assert received==expected_requests
            with factory() as db:
                row=db.get(Stream,ref.stream_id)
                assert row.mcp_scheduled_network_digest==reviewed._scheduled_network_digest
                assert db.scalar(select(Checkpoint.id).where(Checkpoint.stream_id==ref.stream_id)) is not None
            return
        # Fixture-only ordinary product Route enablement. No scheduler
        # start. Re-read the new saved revision and qualify Run Now anew.
        from app.routes.schemas import RouteUpdate
        from app.routes.service import stage_route_update
        with factory.begin() as db:
            stage_route_update(db,route.route_id,RouteUpdate(
                expected_updated_at=route.route_updated_at,enabled=True),request)
        with factory() as db:
            run_ref=read_deployment_reference(db,DeploymentSelection(stream_id=ref.stream_id,
                selected_route_ids=(route.route_id,)))
        pinned=ApprovedProbeRoute(base+"/events","127.0.0.1")
        run_proof=apply(session,"source.runtime_probe_run_once",run_ref,request,
            approved_probe_route=pinned)
        assert run_proof.record_count==12
        denied=session.prepare("run_once",run_ref,request=request,checkpoint=None)
        assert "RUNTIME_EGRESS_AUTHORITY_UNVERIFIED" in denied.blockers
        session.discard_review(request=request)
        run_review=session.prepare("run_once",run_ref,request=request,checkpoint=None,
            approved_probe_route=pinned)
        assert set(run_review.blockers)=={"EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED",
            "RUN_NOW_DISPATCH_ADMISSION_UNVERIFIED"}
        run_id="fa16d938-cc03-448d-a3b9-f0b8f4043ac3"
        session.approve("run_once",run_ref,run_review.review.fingerprint,request=request,
            explicitly_approved=True,operation_id=run_id)
        # Point existing Runtime short sessions to the same private test
        # engine object, not a different catalog or fake runtime.
        from app.runners import stream_runner_db
        monkeypatch.setattr(stream_runner_db,"SessionLocal",factory)
        outcome=session.execute("run_once",run_ref,run_review.review.fingerprint,
            request=request,operation_id=run_id,checkpoint=None)
        assert outcome.run_id==run_id and outcome.state=="RUNTIME_COMPLETED"
        assert outcome.checkpoint_updated and outcome.failed_events==0
        assert not outcome.receiver_confirmed
        receiver.settimeout(2)
        events=[]
        for _ in range(12):
            packet,address=receiver.recvfrom(16384)
            assert address[0]=="127.0.0.1"
            events.append(json.loads(packet[packet.index(b"{"):]))
        assert {e["event_id"] for e in events}==set(range(12))
        assert all(e["email"]!="fixture@example.invalid" for e in events)
        assert session.read_run(run_ref.stream_id,run_id,run_review.review.fingerprint,
            request=request)==outcome
        with factory() as db:
            assert not db.get(Stream,run_ref.stream_id).enabled
            cp=db.scalar(select(Checkpoint).where(Checkpoint.stream_id==run_ref.stream_id))
            assert cp is not None
        assert received==["/events"]*4
    finally:
        receiver.close()
        session.close()
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_approval_and_session_revocation(login):
    factory, authenticate = login
    request = authenticate()
    session = ProductEffectSession(ProductAuthority(factory), request)
    draft = HttpConnectorDraft(name="approval fixture", base_url="https://fixture.invalid")
    review = session.prepare("connector.create", draft, request=request)
    changed = draft.model_copy(update={"name":"other fixture"})
    with pytest.raises(TopologyRejected,match="PRODUCT_REVIEW_UNAVAILABLE_OR_CHANGED"):
        session.approve("connector.create",changed,review.fingerprint,request=request,explicitly_approved=True)
    with pytest.raises(TopologyRejected,match="EXPLICIT_APPROVAL_REQUIRED"):
        session.approve("connector.create",draft,review.fingerprint,request=request,explicitly_approved=False)
    different_login = authenticate()
    with pytest.raises(TopologyRejected,match="PRODUCT_SESSION_CHANGED"):
        session.approve("connector.create",draft,review.fingerprint,request=different_login,explicitly_approved=True)
    viewer_request = authenticate("VIEWER")
    viewer = ProductEffectSession(ProductAuthority(factory),viewer_request)
    with pytest.raises(TopologyRejected,match="PRODUCT_ROLE_FORBIDDEN"):
        viewer.prepare("connector.create",draft,request=viewer_request)
    session.approve("connector.create",draft,review.fingerprint,request=request,explicitly_approved=True)
    with factory.begin() as db:
        user = db.scalar(select(PlatformUser).where(PlatformUser.username=="effect-administrator"))
        user.token_version += 1
    from app.native_mcp.grant_store import GrantRejected
    with pytest.raises(GrantRejected):
        session.execute("connector.create",draft,review.fingerprint,request=request)
    with factory() as db:
        assert db.scalar(select(Connector.id)) is None


def test_real_sdk_binding_and_topology_update(login, db_session):
    from tests.test_native_mcp_topology_product_integration import seed
    factory, authenticate = login
    reference,destination=seed(db_session)
    stream=Stream(name="update fixture",connector_id=reference.connector_id,source_id=reference.source_id,
        enabled=False,status="STOPPED",polling_interval=60)
    db_session.add(stream)
    db_session.flush()
    # A persisted fixture checkpoint is independent of configuration history.
    # Configuration rollback must never restore historical delivery position.
    db_session.add(Checkpoint(stream_id=stream.id,checkpoint_type="CUSTOM_FIELD",
        checkpoint_value_json={"last_success_event":{"id":99}}))
    db_session.commit()
    def checkpoint_snapshot():
        with factory() as db:
            cp=db.scalar(select(Checkpoint).where(Checkpoint.stream_id==stream.id))
            return cp.id,cp.updated_at,cp.checkpoint_type,cp.checkpoint_value_json
    before_checkpoint=checkpoint_snapshot()
    draft=TopologyUpdateDraft(reference=reference,
        stream=StreamEdit(stream_id=stream.id,updated_at=as_utc(stream.updated_at),polling_interval=300))
    request=authenticate()
    session=ProductEffectSession(ProductAuthority(factory),request)
    async def current_request():
        return request
    server=MCPServer("host-owned-test")
    register_product_effect_tools(server,session=session,request_provider=current_request)
    async def exercise():
        names={t.name for t in await server.list_tools()}
        assert "run_saved_stream_once" not in names and "approve" not in names
        assert {"review_http_connector","configure_transform","apply_configuration_rollback",
                "select_discovered_records","review_topology_update","update_disabled_topology"} <= names
        result=await server.call_tool("review_topology_update",{"draft":draft.model_dump(mode="json")})
        assert not result.is_error
        fingerprint=result.structured_content["review_fingerprint"]
        # A real independent host approval, never a model/tool argument.
        await asyncio.to_thread(session.approve,"topology.update",draft,fingerprint,
            request=request,explicitly_approved=True)
        result=await server.call_tool("update_disabled_topology",
            {"draft":draft.model_dump(mode="json"),"review":{"review_fingerprint":fingerprint}})
        assert not result.is_error and result.structured_content["persisted"]
        return fingerprint
    asyncio.run(exercise())
    with factory() as db:
        row=db.get(Stream,draft.stream.stream_id)
        assert row.polling_interval==300 and not row.enabled
        hist=db.scalar(select(PlatformConfigVersion).where(PlatformConfigVersion.entity_type=="STREAM_CONFIG",
            PlatformConfigVersion.entity_id==row.id).order_by(PlatformConfigVersion.version.desc()).limit(1))
        restore=RollbackDraft(entity_type="STREAM_CONFIG",entity_id=row.id,stream_id=row.id,
            source_version_row_id=hist.id,expected_version=hist.version,
            expected_updated_at=as_utc(row.updated_at),target="before")
    assert checkpoint_snapshot()==before_checkpoint
    rollback=apply(session,"revision.scalar_rollback",restore,request)
    assert rollback.new_version>restore.expected_version
    assert not rollback.checkpoint_advanced and not rollback.activated
    assert session.read_rollback(restore,rollback.review_fingerprint,request=request)==rollback
    # Independent session and stale retry prove monotonic history and
    # unchanged delivery position, not merely a receipt's declared flags.
    with pytest.raises(TopologyRejected,match="REVISION_STALE"):
        session.prepare("revision.scalar_rollback",restore,request=request)
    with factory() as db:
        row=db.get(Stream,draft.stream.stream_id)
        assert row.polling_interval==60 and not row.enabled and row.status=="STOPPED"
        tip=db.scalar(select(PlatformConfigVersion.version).where(
            PlatformConfigVersion.entity_type=="STREAM_CONFIG",
            PlatformConfigVersion.entity_id==row.id).order_by(PlatformConfigVersion.version.desc()).limit(1))
        assert tip==rollback.new_version
    assert checkpoint_snapshot()==before_checkpoint

def test_local_host_sdk_wire_review_and_discovery(login,monkeypatch):
    """Real SDK client; independent host UI event, no approval or JWT tool."""
    import time
    import uvicorn
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from app.native_mcp.effect_host import LocalEffectHost
    factory,authenticate=login
    request=authenticate()
    other=authenticate()
    current=[request]
    calls=[]
    class SourceFixture(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            calls.append(self.path)
            from urllib.parse import urlsplit,parse_qs
            after=int(parse_qs(urlsplit(self.path).query).get("after",["0"])[0])
            raw=json.dumps({"items":[{"id":i} for i in range(1,13) if i>after]}).encode()
            self.send_response(200)
            self.send_header("Content-Length",str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    with ThreadingHTTPServer(("127.0.0.1",0),SourceFixture) as source, socket.socket() as listener, socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1",0))
        binding=OwnedFixtureReceiver("SYSLOG_UDP",receiver.getsockname()[1])
        source_thread=threading.Thread(target=source.serve_forever,kwargs={"poll_interval":.02},daemon=True)
        source_thread.start()
        base=f"http://127.0.0.1:{source.server_port}"
        async def current_request(): return current[0]
        def approved_route(kind,draft,req):
            assert kind in {"source.discover","source.cursor_probe","source.runtime_probe"}
            return ApprovedProbeRoute(base+"/events","127.0.0.1")
        host=LocalEffectHost(ProductAuthority(factory),request,request_provider=current_request,
                             probe_route_provider=approved_route,
                             receiver_provider=lambda draft,req:(binding,receiver))
        # Only the test owns this ephemeral loopback listener. The host
        # implementation itself exports stdio, not a public HTTP listener.
        transport=host.server.streamable_http_app(streamable_http_path="/mcp",
            stateless_http=True,json_response=True,host="127.0.0.1",max_request_body_size=65536)
        listener.bind(("127.0.0.1",0))
        server=uvicorn.Server(uvicorn.Config(transport,log_level="warning",access_log=False))
        worker=threading.Thread(target=server.run,kwargs={"sockets":[listener]},daemon=True)
        worker.start()
        try:
            deadline=time.monotonic()+5
            while not server.started and worker.is_alive() and time.monotonic()<deadline:
                time.sleep(.02)
            assert server.started
            async def journey():
                async with streamable_http_client(f"http://127.0.0.1:{listener.getsockname()[1]}/mcp") as (read,write):
                    async with ClientSession(read,write) as client:
                        await client.initialize()
                        names={t.name for t in (await client.list_tools()).tools}
                        assert {"review_http_source_discovery","review_vendor_cursor",
                            "test_reviewed_vendor_cursor","review_runtime_source_probe",
                            "test_reviewed_runtime_source","review_destination_test_delivery",
                            "get_pending_effect_review","get_saved_deployment_reference",
                            "list_connector_inventory"}<=names
                        assert not names & {"approve","decide","pending_for_human","run_saved_stream_once"}
                        draft=HttpConnectorDraft(name="local host wire",base_url=base)
                        args={"draft":draft.model_dump(mode="json")}
                        reviewed=await client.call_tool("review_http_connector",args)
                        assert not reviewed.is_error
                        fingerprint=reviewed.structured_content["review_fingerprint"]
                        assert (await client.call_tool("create_http_connector",args)).is_error
                        display=await asyncio.to_thread(host.review_for_human,request)
                        assert display["draft"]==args["draft"] and display["review_fingerprint"]==fingerprint
                        with pytest.raises(Exception):
                            await asyncio.to_thread(host.decide,other,review_id=display["review_id"],
                                fingerprint=fingerprint,approve=True)
                        await asyncio.to_thread(host.decide,request,review_id=display["review_id"],
                            fingerprint=fingerprint,approve=False)
                        assert not (await client.call_tool("review_http_connector",args)).is_error
                        replacement=await asyncio.to_thread(host.review_for_human,request)
                        assert replacement["review_id"]!=display["review_id"]
                        with pytest.raises(TopologyRejected):
                            await asyncio.to_thread(host.decide,request,review_id=display["review_id"],
                                fingerprint=fingerprint,approve=True)
                        await asyncio.to_thread(host.decide,request,review_id=replacement["review_id"],
                            fingerprint=fingerprint,approve=True)
                        created=await client.call_tool("create_http_connector",args)
                        assert not created.is_error
                        ref=created.structured_content
                        assert (await client.call_tool("create_http_connector",args)).is_error
                        inventory=await client.call_tool("list_connector_inventory",{"offset":0,"limit":10})
                        assert not inventory.is_error and inventory.structured_content["total"]==1
                        discovery={"draft":{"reference":ref,"endpoint":"/events"}}
                        review=await client.call_tool("review_http_source_discovery",discovery)
                        assert not review.is_error and not calls
                        assert (await client.call_tool("discover_http_source",discovery)).is_error and not calls
                        display=await asyncio.to_thread(host.review_for_human,request)
                        assert display["targets"]["source"]["url"]==base+"/events"
                        await asyncio.to_thread(host.decide,request,review_id=display["review_id"],
                            fingerprint=display["review_fingerprint"],approve=True)
                        result=await client.call_tool("discover_http_source",discovery)
                        assert not result.is_error and calls==["/events"]
                        selection={"event_array_path":"$.items","event_root_path":"$"}
                        selected=await client.call_tool("select_discovered_records",{"reference":ref,"selection":selection})
                        assert not selected.is_error and selected.structured_content["total_events"]==12
                        from app.native_mcp.discovery_session import EventCheckpointChoice
                        from app.native_mcp.vendor_cursor import CursorProbeDraft
                        from app.native_mcp.deployment_preflight import DeploymentReference
                        from app.connectors.source_reference import SavedHttpConnectorReference
                        ref=SavedHttpConnectorReference.model_validate(ref)
                        choice=EventCheckpointChoice(field_path="$.id",strategy="cursor",
                            request_parameter="after",vendor_ordering_confirmed=True)
                        stream=new_stream(checkpoint=choice)
                        async def reviewed_effect(review_name,execute_name,args,extra=None):
                            review=await client.call_tool(review_name,args)
                            assert not review.is_error,review
                            display=await asyncio.to_thread(host.review_for_human,request)
                            status=await asyncio.to_thread(host.decide,request,review_id=display["review_id"],
                                fingerprint=display["review_fingerprint"],approve=True)
                            result=await client.call_tool(execute_name,args|(extra(status) if extra else {}))
                            assert not result.is_error,result
                            return result.structured_content
                        cursor={"draft":CursorProbeDraft(reference=ref,selection=stream.selection,choice=choice).model_dump(mode="json")}
                        verified=await reviewed_effect("review_vendor_cursor","test_reviewed_vendor_cursor",cursor,
                            lambda status:{"review":{"review_fingerprint":status["review_fingerprint"]}})
                        assert verified["record_count"]==12 and verified["suffix_count"]==6
                        assert not {"context_digest","route_digest","_expires_at"} & set(verified)
                        destination=NewSyslogDestination(name="wire receiver",destination_type="SYSLOG_UDP",
                            host="127.0.0.1",port=receiver.getsockname()[1],timeout_seconds=1)
                        topology=TopologyDraft(reference=ref,stream=stream,
                            routes=(new_route().model_copy(update={"destination":destination}),))
                        topo={"draft":topology.model_dump(mode="json")}
                        review=await client.call_tool("review_disabled_topology",topo)
                        assert not review.is_error
                        display=await asyncio.to_thread(host.review_for_human,request)
                        await asyncio.to_thread(host.decide,request,review_id=display["review_id"],
                            fingerprint=display["review_fingerprint"],approve=True)
                        saved=await client.call_tool("apply_disabled_topology",topo)
                        assert not saved.is_error
                        data=saved.structured_content
                        dep=await client.call_tool("get_saved_deployment_reference",{"selection":{
                            "stream_id":data["stream_id"],"selected_route_ids":[data["routes"][0]["route_id"]]}})
                        assert not dep.is_error
                        dep_args={"selection":{"stream_id":data["stream_id"],
                            "selected_route_ids":[data["routes"][0]["route_id"]]}}
                        async def current_ref():
                            result=await client.call_tool("get_saved_deployment_reference",dep_args)
                            assert not result.is_error,result
                            return DeploymentReference.model_validate_json(json.dumps(result.structured_content))
                        deployment=await current_ref()
                        transform=tp.TransformDraft(reference=ref,stream_id=deployment.stream_id,
                            stream_updated_at=deployment.stream_updated_at,revision=deployment.transform,
                            global_mapping={"event_id":"$.id"},
                            routes=tuple(tp.RouteTransformEdit(route_id=r.route_id,route_updated_at=r.route_updated_at,
                                revision=r.transform) for r in deployment.routes))
                        await reviewed_effect("review_transform_configuration","configure_transform",
                            {"draft":transform.model_dump(mode="json")})
                        deployment=await current_ref()
                        route=deployment.routes[0]
                        enable=TopologyUpdateDraft(reference=ref,
                            stream=StreamEdit(stream_id=deployment.stream_id,updated_at=deployment.stream_updated_at),
                            routes=(RouteEdit(route_id=route.route_id,updated_at=route.route_updated_at,
                                destination_id=route.destination_id,destination_updated_at=route.destination_updated_at,
                                destination_enabled=True),))
                        await reviewed_effect("review_topology_update","update_disabled_topology",
                            {"draft":enable.model_dump(mode="json")},
                            lambda status:{"review":{"review_fingerprint":status["review_fingerprint"]}})
                        deployment=await current_ref()
                        route=deployment.routes[0]
                        send=DeliveryDraft(destination_id=route.destination_id,
                            destination_updated_at=route.destination_updated_at,count=3)
                        receipt=await reviewed_effect("review_destination_test_delivery","test_destination_delivery",
                            {"draft":send.model_dump(mode="json")})
                        assert receipt["receiver_confirmed"]
                        probe_args={"reference":deployment.model_dump(mode="json"),"operation":"deploy"}
                        proof=await reviewed_effect("review_runtime_source_probe","test_reviewed_runtime_source",
                            probe_args,lambda status:{"review":{"review_fingerprint":status["review_fingerprint"]}})
                        assert proof["record_count"]==12 and proof["profile"]=="EXCLUSIVE_NUMERIC_CURSOR"
                        assert not {"context_digest","sample_digest","route_digest","numeric_query"} & set(proof)
                        from dataclasses import asdict
                        policy={str(deployment.stream_id):{"connector_id":ref.connector_id,
                            "source_id":ref.source_id,"source":asdict(ApprovedProbeRoute(base+"/events","127.0.0.1")),
                            "routes":[{"route_id":route.route_id,"destination_id":route.destination_id,
                                "port":binding.port}],"cursor":{"field_path":"$.id","parameter":"after"}}}
                        monkeypatch.setattr(settings,"APP_ENV","test")
                        monkeypatch.setattr(settings,"GDC_MCP_SCHEDULED_NETWORK",policy)
                        review=await client.call_tool("review_saved_deployment",probe_args|{"checkpoint":None})
                        assert not review.is_error,review
                        assert set(review.structured_content["blockers"])=={"EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED"}
                        display=await asyncio.to_thread(host.review_for_human,request)
                        assert display["targets"]["source"]["url"]==base+"/events"
                        assert display["targets"]["receivers"]==[{"destination_id":route.destination_id,
                            "type":"SYSLOG_UDP","host":"127.0.0.1","port":binding.port}]
                        status=await asyncio.to_thread(host.decide,request,review_id=display["review_id"],
                            fingerprint=display["review_fingerprint"],approve=True)
                        pending=await client.call_tool("get_pending_effect_review",{})
                        assert not pending.is_error,pending
                        pending_status=pending.structured_content
                        if "result" in pending_status:
                            pending_status=pending_status["result"]
                        assert pending_status["operation_id"]==status["operation_id"]
                        op={"operation_id":status["operation_id"],"review_fingerprint":status["review_fingerprint"]}
                        deploy_args={"reference":deployment.model_dump(mode="json"),"operation":op}
                        deployed=await client.call_tool("deploy_reviewed_stream",deploy_args)
                        assert not deployed.is_error,deployed
                        assert deployed.structured_content["catalog_committed"] and not deployed.structured_content["runtime_delivery_confirmed"]
                        reread=await client.call_tool("get_deploy_commit_receipt",deploy_args)
                        assert not reread.is_error
                        assert (await client.call_tool("deploy_reviewed_stream",deploy_args)).is_error
                        current[0]=other
                        assert (await client.call_tool("list_connector_inventory",{"limit":10})).is_error
                        current[0]=request
                        host.close()
                        assert (await client.call_tool("list_connector_inventory",{"limit":10})).is_error
                        return data["stream_id"]
            sid=asyncio.run(journey())
            with factory() as db:
                assert db.get(Stream,sid).enabled
                assert db.scalar(select(Checkpoint.id).where(Checkpoint.stream_id==sid)) is None
            from app.scheduler.scheduler import Scheduler
            from app.scheduler import context_cache
            from app.runners import stream_runner_db
            from app.native_mcp.test_delivery import receive_owned_syslog_packets
            monkeypatch.setattr(stream_runner_db,"SessionLocal",factory)
            context_cache.reset_context_cache_for_tests()
            outcome=Scheduler(streams_provider=lambda:[]).run_stream_by_id(sid)
            assert outcome["checkpoint_updated"] and outcome["transaction_committed"]
            packets=[json.loads(p[p.index(b"{"):]) for p in receive_owned_syslog_packets(binding,receiver,12)]
            assert {e["event_id"] for e in packets}==set(range(1,13))
            assert calls==["/events","/events?after=0","/events?after=6","/events?after=0","/events?after=0"]
            with factory() as db:
                cp=db.scalar(select(Checkpoint).where(Checkpoint.stream_id==sid))
                assert cp.checkpoint_value_json["next_cursor"]==12
        finally:
            host.close()
            server.should_exit=True
            worker.join(5)
            source.shutdown()
            source_thread.join(2)
            assert not worker.is_alive()

def test_one_stream_raw_normalized_migration(login,monkeypatch):
    """Actual SDK-reviewed existing-Stream reuse and two independent wire receivers."""
    from dataclasses import asdict
    from app.native_mcp.effect_host import LocalEffectHost
    from app.native_mcp.topology_plan import ExistingStream
    from app.native_mcp.deployment_preflight import DeploymentReference
    from app.native_mcp.test_delivery import receive_owned_syslog_packets
    from app.mappings.models import Mapping
    from app.route_transform.models import RouteMapping
    from app.destinations.models import Destination
    from app.connectors.source_reference import SavedHttpConnectorReference
    from app.scheduler.scheduler import Scheduler
    from app.scheduler import context_cache
    from app.runners import stream_runner_db

    factory,authenticate=login
    request=authenticate()
    calls=[]
    events=[{"id":i,"message":f"event-{i}","email":"fixture@example.invalid",
             "extra":"fixture-extra-"*30,"nested":{"keep":[1,2]}} for i in range(1,13)]
    class SourceFixture(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            calls.append(self.path)
            raw=json.dumps({"items":events}).encode()
            self.send_response(200)
            self.send_header("Content-Length",str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    with ThreadingHTTPServer(("127.0.0.1",0),SourceFixture) as source, socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as raw_rx, socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as normalized_rx:
        worker=threading.Thread(target=source.serve_forever,kwargs={"poll_interval":.02},daemon=True)
        worker.start()
        base=f"http://127.0.0.1:{source.server_port}"
        pinned=ApprovedProbeRoute(base+"/events","127.0.0.1")
        for sock in (raw_rx,normalized_rx):
            sock.bind(("127.0.0.1",0))
        by_destination={}
        async def current_request(): return request
        host=LocalEffectHost(ProductAuthority(factory),request,request_provider=current_request,
            probe_route_provider=lambda kind,draft,req:pinned,
            receiver_provider=lambda draft,req:by_destination[draft.destination_id])
        async def call(name,args):
            result=await host.server.call_tool(name,args)
            assert not result.is_error,(name,result)
            return result.structured_content
        async def apply_tool(review_name,execute_name,args,correlate=False):
            review=await call(review_name,args)
            display=await asyncio.to_thread(host.review_for_human,request)
            assert display["review_fingerprint"]==review["review_fingerprint"]
            status=await asyncio.to_thread(host.decide,request,review_id=display["review_id"],
                fingerprint=display["review_fingerprint"],approve=True)
            if correlate:
                args=args|{"review":{"review_fingerprint":status["review_fingerprint"]}}
            return await call(execute_name,args)
        def draft_args(draft): return {"draft":draft.model_dump(mode="json")}
        def route_choice(name,sock):
            return new_route().model_copy(update={"name":name,"destination":NewSyslogDestination(
                name=name+" receiver",destination_type="SYSLOG_UDP",host="127.0.0.1",
                port=sock.getsockname()[1],timeout_seconds=1)})
        async def current_ref(sid,route_ids):
            value=await call("get_saved_deployment_reference",{"selection":{"stream_id":sid,
                "selected_route_ids":route_ids}})
            return DeploymentReference.model_validate_json(json.dumps(value))
        async def journey():
            created=await apply_tool("review_http_connector","create_http_connector",
                draft_args(HttpConnectorDraft(name="migration fixture",base_url=base)))
            ref=SavedHttpConnectorReference.model_validate(created)
            await apply_tool("review_http_source_discovery","discover_http_source",
                draft_args(HttpDiscoveryDraft(reference=ref,endpoint="/events")))
            initial=await apply_tool("review_disabled_topology","apply_disabled_topology",
                draft_args(TopologyDraft(reference=ref,stream=new_stream(),
                    routes=(route_choice("original raw",raw_rx),))))
            sid=initial["stream_id"]
            raw_id=initial["routes"][0]["route_id"]
            before=await current_ref(sid,[raw_id])
            # Establish original raw mapping and extraction before adding
            # a sibling. No duplicate Stream or modification of raw Route.
            raw_mapping=tp.TransformDraft(reference=ref,stream_id=sid,
                stream_updated_at=before.stream_updated_at,revision=before.transform,
                global_mapping={},global_unmapped_fields_policy="pass_through",
                routes=tuple(tp.RouteTransformEdit(route_id=r.route_id,route_updated_at=r.route_updated_at,
                    revision=r.transform) for r in before.routes))
            saved=await apply_tool("review_transform_configuration","configure_transform",draft_args(raw_mapping))
            assert saved["effective"][0]["unmapped_fields_policy"]=="pass_through"
            before=await current_ref(sid,[raw_id])
            original=before.routes[0]
            added=await apply_tool("review_disabled_topology","apply_disabled_topology",draft_args(
                TopologyDraft(reference=ref,stream=ExistingStream(stream_id=sid,updated_at=before.stream_updated_at),
                    routes=(route_choice("normalized",normalized_rx),))))
            assert added["stream_id"]==sid
            normalized_id=added["routes"][0]["route_id"]
            assert normalized_id!=raw_id
            ids=[raw_id,normalized_id]
            deployment=await current_ref(sid,ids)
            assert next(r for r in deployment.routes if r.route_id==raw_id)==original
            edits=tuple(tp.RouteTransformEdit(route_id=r.route_id,route_updated_at=r.route_updated_at,
                revision=r.transform,mapping=tp.MappingOverride(mode="replace",
                    fields={"event_id":"$.id","message":"$.message","email":"$.email"},
                    unmapped_fields_policy="drop_unmapped") if r.route_id==normalized_id else None)
                for r in deployment.routes)
            transform=tp.TransformDraft(reference=ref,stream_id=sid,stream_updated_at=deployment.stream_updated_at,
                revision=deployment.transform,routes=edits)
            receipt=await apply_tool("review_transform_configuration","configure_transform",draft_args(transform))
            effective={r["route_id"]:r for r in receipt["effective"]}
            assert effective[raw_id]["mapping_count"]==0 and effective[raw_id]["unmapped_fields_policy"]=="pass_through"
            assert effective[normalized_id]["mapping_count"]==3 and effective[normalized_id]["unmapped_fields_policy"]=="drop_unmapped"
            deployment=await current_ref(sid,ids)
            governance=gp.GovernanceDraft(reference=ref,stream_id=sid,
                stream_updated_at=deployment.stream_updated_at,transform=deployment.transform,
                inventory=deployment.rules,routes=tuple(gp.RouteGovernance(route_id=r.route_id,
                    route_updated_at=r.route_updated_at,transform=r.transform,inventory=r.rules,
                    create=gp.RuleCreates(protection=(gp.ProtectionChoice(field_path="$.email",
                        sensitivity_class="pii",protection_mode="full_mask"),)) if r.route_id==normalized_id
                    else gp.RuleCreates()) for r in deployment.routes))
            await apply_tool("review_governance_configuration","configure_governance",draft_args(governance))
            deployment=await current_ref(sid,ids)
            assert next(r for r in deployment.routes if r.route_id==raw_id)==original
            assert deployment.transform==before.transform
            with factory() as db:
                assert db.scalar(select(Stream.id))==sid
                assert len(db.scalars(select(Stream)).all())==1
                assert db.scalar(select(Checkpoint.id).where(Checkpoint.stream_id==sid)) is None
                assert db.scalar(select(Mapping).where(Mapping.stream_id==sid)).field_mappings_json=={"unmapped_fields_policy":"pass_through"}
                assert db.scalar(select(RouteMapping).where(RouteMapping.route_id==raw_id)) is None
            # Enable only the two exclusive destinations; then test each.
            enable=TopologyUpdateDraft(reference=ref,stream=StreamEdit(stream_id=sid,updated_at=deployment.stream_updated_at),
                routes=tuple(RouteEdit(route_id=r.route_id,updated_at=r.route_updated_at,
                    destination_id=r.destination_id,destination_updated_at=r.destination_updated_at,
                    destination_enabled=True) for r in deployment.routes))
            await apply_tool("review_topology_update","update_disabled_topology",draft_args(enable),True)
            deployment=await current_ref(sid,ids)
            for r in deployment.routes:
                sock=raw_rx if r.route_id==raw_id else normalized_rx
                by_destination[r.destination_id]=(OwnedFixtureReceiver("SYSLOG_UDP",sock.getsockname()[1]),sock)
                proof=await apply_tool("review_destination_test_delivery","test_destination_delivery",
                    draft_args(DeliveryDraft(destination_id=r.destination_id,destination_updated_at=r.destination_updated_at,count=3)))
                assert proof["receiver_confirmed"]
            probe={"reference":deployment.model_dump(mode="json"),"operation":"deploy"}
            proof=await apply_tool("review_runtime_source_probe","test_reviewed_runtime_source",probe,True)
            assert proof["record_count"]==12
            # Host-owned private test policy only. No external permission or
            # changes to the running development service.
            monkeypatch.setattr(settings,"APP_ENV","test")
            monkeypatch.setattr(settings,"GDC_MCP_SCHEDULED_NETWORK",{str(sid):{
                "connector_id":ref.connector_id,"source_id":ref.source_id,"source":asdict(pinned),
                "routes":[{"route_id":r.route_id,"destination_id":r.destination_id,
                    "port":by_destination[r.destination_id][0].port} for r in deployment.routes]}})
            review=await call("review_saved_deployment",probe|{"checkpoint":None})
            assert set(review["blockers"])=={"EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED"}
            display=await asyncio.to_thread(host.review_for_human,request)
            status=await asyncio.to_thread(host.decide,request,review_id=display["review_id"],
                fingerprint=display["review_fingerprint"],approve=True)
            op={"operation_id":status["operation_id"],"review_fingerprint":status["review_fingerprint"]}
            deployed=await call("deploy_reviewed_stream",{"reference":deployment.model_dump(mode="json"),"operation":op})
            assert deployed["catalog_committed"]
            return sid,raw_id,normalized_id
        try:
            sid,raw_id,normalized_id=asyncio.run(journey())
            host.close()
            monkeypatch.setattr(stream_runner_db,"SessionLocal",factory)
            context_cache.reset_context_cache_for_tests()
            outcome=Scheduler(streams_provider=lambda:[]).run_stream_by_id(sid)
            assert outcome["checkpoint_updated"] and outcome["transaction_committed"]
            actual={}
            sizes={}
            for name,sock in (("raw",raw_rx),("normalized",normalized_rx)):
                packets=list(receive_owned_syslog_packets(OwnedFixtureReceiver("SYSLOG_UDP",sock.getsockname()[1]),sock,12))
                actual[name]=[json.loads(p[p.index(b"{"):]) for p in packets]
                sizes[name]=sum(map(len,packets))
            # The existing classification stage stamps its metadata on
            # both routes. The original source fields remain byte-value
            # equivalent; do not disable governance to force raw equality.
            assert sorted(actual["raw"],key=lambda e:e["id"])==[
                e|{"classification_level":"CONFIDENTIAL"} for e in events]
            normalized=sorted(actual["normalized"],key=lambda e:e["event_id"])
            assert [e["event_id"] for e in normalized]==list(range(1,13))
            from app.runtime.dataplane import full_mask_value
            assert all(set(e)=={"event_id","message","email","classification_level"}
                and e["message"]==f"event-{e['event_id']}"
                and e["email"]==full_mask_value("fixture@example.invalid")
                and e["email"]!="fixture@example.invalid"
                and e["classification_level"]=="CONFIDENTIAL" for e in normalized)
            assert sizes["normalized"]<sizes["raw"]
            assert calls==["/events"]*3
            with factory() as db:
                assert len(db.scalars(select(Stream)).all())==1
                assert len(db.scalars(select(Checkpoint).where(Checkpoint.stream_id==sid)).all())==1
            print(json.dumps({"source_gets":len(calls),"runtime_fetches":1,
                "raw_received":len(actual["raw"]),"normalized_received":len(normalized),
                "raw_wire_bytes":sizes["raw"],"normalized_wire_bytes":sizes["normalized"],
                "checkpoint_updated":True}))
        finally:
            host.close()
            source.shutdown()
            worker.join(2)
