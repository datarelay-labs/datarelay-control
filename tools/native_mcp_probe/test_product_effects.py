"""Minimum actual product-provider smoke; isolated signed login and private DB."""
import asyncio
import json
import threading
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
from app.native_mcp.topology_plan import TopologyDraft, TopologyRejected
from app.native_mcp.topology_update import StreamEdit, TopologyUpdateDraft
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


def test_real_login_provider_connector_discovery_topology(login):
    factory, authenticate = login
    request = authenticate()
    session = ProductEffectSession(ProductAuthority(factory), request)
    received = []
    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            received.append(self.path)
            body = json.dumps({"items":[{"id":i, "email":"fixture@example.invalid"} for i in range(12)]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1",0), Fixture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        draft = HttpConnectorDraft(name="provider connector",base_url=base)
        reference = apply(session, "connector.create", draft, request)
        discovery = HttpDiscoveryDraft(reference=reference,endpoint="/events")
        candidates = apply(session, "source.discover", discovery, request,
            approved_probe_route=ApprovedProbeRoute(base+"/events", "127.0.0.1"))
        assert received == ["/events"] and candidates.record_paths
        stream_draft = new_stream()
        selected = session.select_records(reference, stream_draft.selection, request=request)
        assert selected.total_events == 12 and "fixture@example.invalid" not in selected.model_dump_json()
        topology = TopologyDraft(reference=reference, stream=stream_draft, routes=(new_route(),))
        receipt = apply(session, "topology.create", topology, request)
        with factory() as db:
            row = db.get(Stream, receipt.stream_id)
            assert not row.enabled and row.status == "STOPPED"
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
        deployment=session.prepare("deploy",ref,request=request)
        assert "DESTINATION_RECEIPT_UNVERIFIED" in deployment.blockers
        with pytest.raises(TopologyRejected,match="DEPLOYMENT_EVIDENCE_INCOMPLETE"):
            session.approve("deploy",ref,deployment.review.fingerprint,request=request,
                explicitly_approved=True,operation_id="c986ed64-99a0-4c8a-b68e-b779f69699d9")
        session.discard_review(request=request)
        with factory() as db:
            assert not db.get(Stream,ref.stream_id).enabled
        assert received == ["/events"]
    finally:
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
    db_session.commit()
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
    rollback=apply(session,"revision.scalar_rollback",restore,request)
    assert session.read_rollback(restore,rollback.review_fingerprint,request=request)==rollback
    with factory() as db:
        assert db.get(Stream,draft.stream.stream_id).polling_interval==60
