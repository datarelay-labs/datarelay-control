"""Host-owned Control effect adapter, not mounted and not an MCP write grant."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field, replace
import socket
from threading import RLock
from time import monotonic
from uuid import UUID, uuid4

from fastapi import Request
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from app.auth.role_guard import resolve_auth_context
from app.auth.route_access import evaluate_http_access
from app.config import settings
from app.connectors.models import Connector
from app.connectors.schemas import ConnectorCreate
from app.connectors.source_reference import read_saved_http_reference
from app.http.bounded_probe import ApprovedProbeRoute
from app.native_mcp.configuration_review import (
    ConfigurationImpact, ConfigurationReview, _actor, _canonical, build_review,
    read_only_review, verify_review,
)
from app.native_mcp.connector_plan import HttpConnectorDraft, validate_http_connector_draft
from app.native_mcp.connector_reference import HttpDiscoveryDraft, prepare_discovery_requests
from app.native_mcp.discovery_session import fetch_bound_sample, confirm_event_checkpoint
from app.native_mcp.discovery_analysis import RecordSelection, _bounded_payload
from app.native_mcp.discovery_session import EventCheckpointChoice
from app.native_mcp.vendor_cursor import CursorProbeDraft, capture_cursor_context, probe_vendor_cursor
from app.native_mcp.deployment_action_review import (
    DeploymentActionReview, review_deployment_action, recheck_locked_deployment_action,
    capture_reviewed_run_context,
)
from app.native_mcp.deployment_preflight import DeploymentReference
from app.native_mcp.runtime_source_probe import _capture as capture_runtime_probe, probe_runtime_source
from app.native_mcp.governance_plan import (
    GovernanceDraft, FAMILIES, review_governance, apply_reviewed_governance,
)
from app.native_mcp.pipeline_preview import SavedRoutePreviewReference, preview_saved_route
from app.native_mcp.product_authority import ProductAuthority
from app.native_mcp.revision_rollback import (
    RollbackDraft, review_scalar_rollback, apply_reviewed_scalar_rollback,
    read_scalar_rollback_receipt_by_reference,
)
from app.native_mcp.test_delivery import (
    TestDeliveryDraft, OwnedFixtureReceiver, ReviewedFixtureDelivery,
    review_fixture_delivery, send_reviewed_fixture, observe_owned_syslog_receipt, require_owned_receiver_socket,
)
from app.native_mcp.topology_plan import TopologyDraft, ExistingDestination, ExistingStream, TopologyRejected
from app.native_mcp.topology_transaction import review_disabled_topology, apply_reviewed_disabled_topology
from app.native_mcp.topology_update import TopologyUpdateDraft, review_topology_update, apply_reviewed_topology_update
from app.native_mcp.transform_plan import TransformDraft, review_transform, apply_reviewed_transform
from app.runtime.deploy_commit import DeployCommitAttempt, read_deploy_commit_receipt
from app.runtime.manual_run_attempt import ManualRunAttempt, read_manual_run_evidence
from app.streams.models import Stream
from app.config_concurrency import as_utc

REVIEW_TTL_SECONDS = 120

_TYPES = {
    "connector.create": HttpConnectorDraft, "source.discover": HttpDiscoveryDraft,
    "source.cursor_probe": CursorProbeDraft,
    "topology.create": TopologyDraft, "topology.update": TopologyUpdateDraft,
    "transform.configure": TransformDraft, "governance.create": GovernanceDraft,
    "revision.scalar_rollback": RollbackDraft, "fixture.test_delivery": TestDeliveryDraft,
    "deploy": DeploymentReference, "run_once": DeploymentReference,
    "source.runtime_probe": DeploymentReference, "source.runtime_probe_run_once": DeploymentReference,
}


@dataclass(repr=False)
class _Pending:
    kind: str
    draft: object
    review: ConfigurationReview
    detail: object
    expires: float
    approved: bool = False
    operation_id: str | None = None
    receiver_socket: object | None = None
    review_id: str = field(default_factory=lambda: uuid4().hex)
    probe_route: ApprovedProbeRoute | None = None


def _reference_paths(ref):
    return [("GET", f"/connectors/{ref.connector_id}"), ("GET", f"/sources/{ref.source_id}")]


def _paths(kind, draft):
    """Exact existing product paths; no caller-supplied verb or path."""
    if kind == "connector.create":
        return [("POST", "/connectors/")]
    if kind in ("source.discover","source.cursor_probe"):
        return _reference_paths(draft.reference) + [("POST", "/runtime/api-test/http")]
    if kind == "fixture.test_delivery":
        return [("GET", f"/destinations/{draft.destination_id}"),
                ("POST", f"/destinations/{draft.destination_id}/test-delivery")]
    if kind == "revision.scalar_rollback":
        paths = [("GET", f"/streams/{draft.stream_id}"),
                 ("GET", "/admin/config-versions"),
                 ("POST", f"/admin/config-versions/{draft.source_version_row_id}/apply-snapshot")]
        if draft.entity_type == "ROUTE_CONFIG":
            paths.append(("PUT", f"/routes/{draft.entity_id}"))
        else:
            paths.append(("PUT", f"/streams/{draft.entity_id}"))
        return paths
    paths = _reference_paths(draft.reference)
    if kind == "topology.create":
        paths.append(("POST", "/routes/"))
        if type(draft.stream) is ExistingStream:
            paths.append(("GET", f"/streams/{draft.stream.stream_id}"))
        else:
            paths.append(("POST", "/streams/"))
        for choice in draft.routes:
            dest = choice.destination
            paths.append(("GET", f"/destinations/{dest.destination_id}") if type(dest) is ExistingDestination
                         else ("POST", "/destinations/"))
    elif kind == "topology.update":
        sid = draft.stream.stream_id
        paths.append(("PUT", f"/streams/{sid}"))
        for route in draft.routes:
            paths.extend((("PUT", f"/routes/{route.route_id}"),
                          ("PUT", f"/destinations/{route.destination_id}")))
    elif kind == "transform.configure":
        sid = draft.stream_id
        paths.append(("POST", f"/runtime/streams/{sid}/mapping-ui/save"))
        for route in draft.routes:
            paths.extend((("POST", f"/runtime/routes/{route.route_id}/mapping-ui/save"),
                          ("POST", f"/runtime/routes/{route.route_id}/enrichment-ui/save")))
    elif kind == "governance.create":
        for scope, sid, bundle in (("streams", draft.stream_id, draft.create),
                                   *(("routes", r.route_id, r.create) for r in draft.routes)):
            paths.extend(("POST", f"/runtime/{scope}/{sid}/{family}-rules")
                         for family in FAMILIES if getattr(bundle, family))
    elif kind in ("source.runtime_probe", "source.runtime_probe_run_once"):
        paths.extend([("GET", f"/streams/{draft.stream_id}"), ("POST", "/runtime/api-test/http")])
        for route in draft.routes:
            paths.extend([("GET", f"/routes/{route.route_id}"), ("GET", f"/destinations/{route.destination_id}")])
    elif kind in ("deploy", "run_once"):
        sid = draft.stream_id
        paths.append(("POST", f"/runtime/streams/{sid}/{'start' if kind == 'deploy' else 'run-once'}"))
        for route in draft.routes:
            paths.append(("GET", f"/destinations/{route.destination_id}"))
            paths.append(("PUT" if kind == "deploy" and route.selected else "GET",
                          f"/routes/{route.route_id}"))
    else:
        raise TopologyRejected("EFFECT_UNSUPPORTED")
    return paths


class ProductEffectSession:
    """One trusted human-session context; never construct from tool arguments.

    The hosting application must independently present the exact review to
    the human and invoke approve() only from that authenticated approval
    event. No client-supplied approval flag, JWT, egress route or receiver.
    This object holds no bearer token. A single pending review is consumed
    before any effect and cannot be reused after failure or uncertainty.
    """

    def __init__(self, authority: ProductAuthority, request: Request):
        if type(authority) is not ProductAuthority or not isinstance(authority.session_factory, sessionmaker):
            raise TopologyRejected("PRODUCT_AUTHORITY_REQUIRED")
        self._authority = authority
        self._factory = authority.session_factory
        self._session = authority.authenticate_human(request)
        self._lock = RLock()
        self._pending = None
        self._sample = None
        self._runtime_probe = None
        self._receiver_proofs = {}
        self._receiver_sockets = {}
        self._closed = False
        self._authorize(request, [])

    def _authorize(self, request, paths):
        if self._closed or self._authority.authenticate_human(request) != self._session:
            raise TopologyRejected("PRODUCT_SESSION_CHANGED")
        # The existing resolver must derive audit identity from this verified
        # JWT, never from a cached or caller-injected developer role.
        request.state.auth = None
        ctx = resolve_auth_context(request)
        identity = self._session.identity
        if (ctx.source != "jwt" or ctx.user_id != identity.subject or ctx.role != identity.role
                or ctx.token_version != identity.token_epoch or ctx.must_change_password
                or ctx.mfa_verified != identity.mfa_verified):
            raise TopologyRejected("PRODUCT_AUTHORITY_REQUIRED")
        for method, path in paths:
            if evaluate_http_access(role=ctx.role, method=method,
                                    path=settings.API_PREFIX.rstrip("/") + path) is not None:
                raise TopologyRejected("PRODUCT_ROLE_FORBIDDEN")
        return request

    def close(self):
        with self._lock:
            self._pending = self._sample = self._runtime_probe = None
            self._receiver_proofs.clear()
            self._receiver_sockets.clear()
            self._closed = True

    def _sample_for(self, ref):
        sample = self._sample
        if sample is None or sample._draft.reference != ref:
            raise TopologyRejected("OWNED_SAMPLE_REQUIRED")
        with self._factory() as db:
            sample._check(db)
        return sample

    @staticmethod
    def _draft(kind, draft):
        if kind not in _TYPES or type(draft) is not _TYPES[kind]:
            raise TopologyRejected("EFFECT_DRAFT_REQUIRED")
        return _TYPES[kind].model_validate(deepcopy(draft.model_dump()))

    def prepare(self, kind, draft, *, request, approved_probe_route=None, fixture_receiver=None,
                fixture_receiver_socket=None, checkpoint=None):
        """Trusted host prepares an exact intent. No effects, no approval."""
        with self._lock:
            draft = self._draft(kind, draft)
            self._authorize(request, _paths(kind, draft))
            # Do not let a new tool review replace a pending human decision.
            if self._pending is not None and monotonic() < self._pending.expires:
                raise TopologyRejected("PENDING_REVIEW_EXISTS")
            self._pending = None
            detail = None
            f = self._factory
            if kind == "connector.create":
                if not validate_http_connector_draft(draft.model_dump()).valid:
                    raise TopologyRejected("CONNECTOR_DRAFT_INVALID")
                def read(db):
                    if db.scalar(select(Connector.id).where(Connector.name == draft.name).limit(1)) is not None:
                        raise TopologyRejected("CONNECTOR_NAME_ALREADY_PRESENT")
                    return build_review(f, kind, draft, draft,
                        (ConfigurationImpact("CONNECTOR", None, "CREATE_STOPPED"),), request)
                review = read_only_review(f, read)
            elif kind == "source.discover":
                if type(approved_probe_route) is not ApprovedProbeRoute:
                    raise TopologyRejected("APPROVED_PROBE_ROUTE_REQUIRED")
                detail = approved_probe_route
                def read(db):
                    prepare_discovery_requests(db, draft)
                    return build_review(f, kind, draft, detail,
                        (ConfigurationImpact("SOURCE", draft.reference.source_id, "BOUNDED_DISCOVERY"),), request)
                review = read_only_review(f, read)
            elif kind == "source.cursor_probe":
                if type(approved_probe_route) is not ApprovedProbeRoute:
                    raise TopologyRejected("APPROVED_PROBE_ROUTE_REQUIRED")
                detail = approved_probe_route
                sample = self._sample_for(draft.reference)
                def read(db):
                    context,_,_,_,_,values = capture_cursor_context(db,draft,sample)
                    return build_review(f,kind,draft,{"context":context,"route":detail,
                        "query_positions":[0,values[len(values)//2-1]]},
                        (ConfigurationImpact("SOURCE",draft.reference.source_id,"BOUNDED_CURSOR_TEST"),),request)
                review=read_only_review(f,read)
            elif kind in ("source.runtime_probe", "source.runtime_probe_run_once"):
                if type(approved_probe_route) is not ApprovedProbeRoute:
                    raise TopologyRejected("APPROVED_PROBE_ROUTE_REQUIRED")
                detail = approved_probe_route
                sample = self._sample_for(draft.reference)
                def read(db):
                    digest, *_ = capture_runtime_probe(db, draft, sample, run_once=kind.endswith("run_once"))
                    return build_review(f, kind, draft, {"context":digest,"route":detail},
                        (ConfigurationImpact("STREAM", draft.stream_id, "BOUNDED_RUNTIME_SOURCE_PROBE"),), request)
                review = read_only_review(f, read)
            elif kind == "topology.create":
                # Reuse-only topology has no mandatory discovery sample.
                if type(draft.stream) is not ExistingStream:
                    detail = self._sample_for(draft.reference)
                review = review_disabled_topology(f, draft, request=request, sample=detail)
            elif kind == "topology.update":
                review = review_topology_update(f, draft, request=request)
            elif kind == "transform.configure":
                review = review_transform(f, draft, request=request)
            elif kind == "governance.create":
                review = review_governance(f, draft, request=request)
            elif kind == "revision.scalar_rollback":
                review = review_scalar_rollback(f, draft, request=request)
            elif kind == "fixture.test_delivery":
                if type(fixture_receiver) is not OwnedFixtureReceiver:
                    raise TopologyRejected("OWNED_FIXTURE_RECEIVER_REQUIRED")
                if fixture_receiver_socket is not None:
                    require_owned_receiver_socket(fixture_receiver,fixture_receiver_socket)
                detail = review_fixture_delivery(f, draft, request=request, receiver=fixture_receiver)
                review = detail.review
            else:
                # Supply only exact matching, live observations. They are
                # rechecked with the catalog, including inside execution locks.
                from hashlib import sha256
                probe = self._runtime_probe
                if probe is not None and (monotonic() >= probe._expires_at
                        or probe.reference_digest != sha256(_canonical(draft)).hexdigest()):
                    probe = None
                proofs = tuple(self._receiver_proofs[r.destination_id]
                    for r in sorted(draft.routes,key=lambda r:r.destination_id) if r.selected
                    and r.destination_id in self._receiver_proofs
                    and self._receiver_proofs[r.destination_id].destination_updated_at == r.destination_updated_at
                    and monotonic() < self._receiver_proofs[r.destination_id]._expires_at)
                # More than one selected Route may share a Destination.
                proofs = tuple({p.destination_id:p for p in proofs}.values())
                detail = review_deployment_action(f, draft, self._sample_for(draft.reference),
                    request=request, operation=kind, checkpoint=checkpoint,
                    runtime_probe=probe, receiver_proofs=proofs,
                    run_probe_route=approved_probe_route if kind == "run_once" else None)
                review = detail.review
            self._pending = _Pending(kind, draft, review, detail, monotonic() + REVIEW_TTL_SECONDS,
                receiver_socket=fixture_receiver_socket if kind == "fixture.test_delivery" else None,
                probe_route=approved_probe_route)
            # Internal trusted host only; public projection must exclude private review bytes.
            return detail if type(detail) is DeploymentActionReview else review

    def _match(self, kind, draft, fingerprint, request):
        draft = self._draft(kind, draft)
        self._authorize(request, _paths(kind, draft))
        p = self._pending
        if (p is None or monotonic() >= p.expires or p.kind != kind
                or p.review.fingerprint != fingerprint or p.review._actor != _actor(request)
                or p.review._draft_bytes != _canonical(draft)):
            raise TopologyRejected("PRODUCT_REVIEW_UNAVAILABLE_OR_CHANGED")
        return p

    @staticmethod
    def _require_deployment_evidence(review, *, admitted=False, before_admission=False):
        # Explicit human approval is established by the separate host event.
        # Runtime admission can only be established inside the actual loader.
        # All independent evidence blockers remain hard gates.
        permitted = {"EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED"}
        if admitted or before_admission:
            permitted.add("RUN_NOW_DISPATCH_ADMISSION_UNVERIFIED")
        if any(code not in permitted for code in review.blockers):
            raise TopologyRejected("DEPLOYMENT_EVIDENCE_INCOMPLETE")

    def approve(self, kind, draft, fingerprint, *, request, explicitly_approved, operation_id=None):
        """Trusted human approval event only. Never register this as a tool."""
        with self._lock:
            p = self._match(kind, draft, fingerprint, request)
            if explicitly_approved is not True or p.approved:
                raise TopologyRejected("EXPLICIT_APPROVAL_REQUIRED")
            if type(p.detail) is DeploymentActionReview:
                self._require_deployment_evidence(p.detail, before_admission=kind == "run_once")
                try:
                    if type(operation_id) is not str or str(UUID(operation_id)) != operation_id:
                        raise ValueError()
                except (ValueError, TypeError, AttributeError):
                    raise TopologyRejected("DEPLOYMENT_OPERATION_ID_REQUIRED") from None
                p.operation_id = operation_id
            elif operation_id is not None:
                raise TopologyRejected("EFFECT_OPERATION_ID_UNEXPECTED")
            p.approved = True

    def pending_status(self, *, request):
        """Correlation only; safe for an already bound local MCP client."""
        with self._lock:
            self._authorize(request, [])
            p=self._pending
            if p is None or monotonic()>=p.expires:
                return None
            self._authorize(request,_paths(p.kind,p.draft))
            return {"kind":p.kind,"review_fingerprint":p.review.fingerprint,
                    "approved":p.approved,"operation_id":p.operation_id}

    def pending_for_human(self, *, request):
        """Host-only display data, never an MCP tool or public HTTP response.

        Exact model-authored draft and target, not private prepared config,
        credential values, sample payloads or bearer tokens.
        """
        from app.native_mcp.configuration_tools import _review_summary
        with self._lock:
            status=self.pending_status(request=request)
            if status is None:
                return None
            p=self._pending
            summary=_review_summary(p.detail if type(p.detail) is DeploymentActionReview else p.review,
                                    operation=p.kind)
            targets={}
            if p.probe_route is not None:
                targets["source"]={"url":p.probe_route.url,"address":p.probe_route.address,
                    "timeout_seconds":p.probe_route.timeout_seconds,
                    "max_response_bytes":p.probe_route.max_response_bytes}
            if type(p.detail) is ReviewedFixtureDelivery:
                targets["destination"]={"host":"127.0.0.1","port":p.detail._receiver.port,
                    "type":p.detail._receiver.destination_type}
            if type(p.detail) is DeploymentActionReview:
                targets["checkpoint"]=(None if p.detail.checkpoint is None else
                    p.detail.checkpoint.model_dump(mode="json"))
                targets["selected_route_ids"]=list(p.detail.selected_route_ids)
                targets["unselected_route_ids"]=list(p.detail.unselected_route_ids)
                targets["receivers"]=[{"destination_id":proof.destination_id,
                    "type":proof.destination_type,"host":"127.0.0.1","port":proof.receiver_port}
                    for proof in p.detail._receiver_proofs]
                if p.detail._scheduled_network_digest is not None:
                    from app.runtime.scheduled_network import require_current_profile
                    profile=require_current_profile(p.detail.stream_id,p.detail._scheduled_network_digest)
                    targets["source"]={"url":profile.source.url,"address":profile.source.address,
                        "timeout_seconds":profile.source.timeout_seconds,
                        "max_response_bytes":profile.source.max_response_bytes}
            return {**status,"review_id":p.review_id,"draft":p.draft.model_dump(mode="json"),
                    "review":summary.model_dump(mode="json"),"targets":targets}

    def decide_pending(self, review_id, fingerprint, *, request, approve):
        """Host-only authenticated human event for the exact displayed instance."""
        with self._lock:
            self._authorize(request,[])
            p=self._pending
            if (type(approve) is not bool or p is None or p.review_id!=review_id
                    or p.review.fingerprint!=fingerprint or monotonic()>=p.expires):
                raise TopologyRejected("PRODUCT_REVIEW_UNAVAILABLE_OR_CHANGED")
            if not approve:
                self._pending=None
                return None
            operation_id=str(uuid4()) if p.kind in {"deploy","run_once"} else None
            self.approve(p.kind,p.draft,fingerprint,request=request,explicitly_approved=True,
                         operation_id=operation_id)
            return self.pending_status(request=request)

    def discard_review(self, *, request):
        with self._lock:
            self._authorize(request, [])
            self._pending = None

    def execute(self, kind, draft, fingerprint, *, request, operation_id=None, checkpoint=None):
        """Consume once. Existing product services revalidate locked revisions."""
        with self._lock:
            p = self._match(kind, draft, fingerprint, request)
            if not p.approved:
                raise TopologyRejected("EXPLICIT_APPROVAL_REQUIRED")
            if type(p.detail) is DeploymentActionReview:
                if (p.operation_id is None or operation_id != p.operation_id
                        or kind == "run_once" and checkpoint != p.detail.checkpoint):
                    raise TopologyRejected("DEPLOYMENT_OPERATION_CONTEXT_CHANGED")
                self._require_deployment_evidence(p.detail, before_admission=kind == "run_once")
            self._pending = None
            draft = p.draft
            f = self._factory
            if kind == "connector.create":
                from app.connectors.router import create_connector
                # The existing route owns creation, commit, audit and cache.
                def read(db):
                    if db.scalar(select(Connector.id).where(Connector.name == draft.name).limit(1)) is not None:
                        raise TopologyRejected("CONNECTOR_NAME_ALREADY_PRESENT")
                    verify_review(f, p.review, kind, draft, draft,
                        (ConfigurationImpact("CONNECTOR", None, "CREATE_STOPPED"),), request)
                payload = ConnectorCreate(**draft.model_dump(), status="STOPPED", verify_ssl=True,
                                          auth_health_check_interval="disabled")
                with f() as db:
                    if db.get_bind().dialect.name != "postgresql":
                        raise TopologyRejected("POSTGRESQL_TRANSACTION_REQUIRED")
                    # Serialize same-name provider creates through the product
                    # handler's own commit. This does not impose a global name
                    # uniqueness rule on ordinary REST callers.
                    db.execute(text("SET LOCAL lock_timeout = '5s'"))
                    db.execute(text("SET LOCAL statement_timeout = '15s'"))
                    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                               {"key": "mcp_connector_create:" + draft.name})
                    read(db)
                    result = asyncio.run(create_connector(payload, request, db))
                    return read_saved_http_reference(db, result.id)
            if kind == "source.discover":
                self._sample = self._runtime_probe = None
                def read(db):
                    prepare_discovery_requests(db, draft)
                    verify_review(f, p.review, kind, draft, p.detail,
                        (ConfigurationImpact("SOURCE", draft.reference.source_id, "BOUNDED_DISCOVERY"),), request)
                read_only_review(f, read)
                with f() as db:
                    sample = fetch_bound_sample(db, draft, p.detail)
                    candidates = sample.candidates(db)
                self._sample = sample
                return candidates
            if kind == "source.cursor_probe":
                sample = replace(self._sample_for(draft.reference),_cursor_proof=None)
                self._sample = sample
                def read(db):
                    context,_,_,_,_,values=capture_cursor_context(db,draft,sample)
                    verify_review(f,p.review,kind,draft,{"context":context,"route":p.detail,
                        "query_positions":[0,values[len(values)//2-1]]},
                        (ConfigurationImpact("SOURCE",draft.reference.source_id,"BOUNDED_CURSOR_TEST"),),request)
                    return context
                expected=read_only_review(f,read)
                proof=probe_vendor_cursor(f,draft,sample,p.detail,expected_context=expected)
                self._sample=replace(sample,_cursor_proof=proof)
                return proof
            if kind in ("source.runtime_probe", "source.runtime_probe_run_once"):
                self._runtime_probe = None
                sample = self._sample_for(draft.reference)
                def read(db):
                    digest, *_ = capture_runtime_probe(db, draft, sample, run_once=kind.endswith("run_once"))
                    verify_review(f, p.review, kind, draft, {"context":digest,"route":p.detail},
                        (ConfigurationImpact("STREAM", draft.stream_id, "BOUNDED_RUNTIME_SOURCE_PROBE"),), request)
                    return digest
                expected = read_only_review(f, read)
                proof = probe_runtime_source(f, draft, sample, p.detail, expected_context_digest=expected,
                    run_once=kind.endswith("run_once"))
                self._runtime_probe = proof
                return proof
            if kind == "topology.create":
                if p.detail is not None and p.detail is not self._sample:
                    raise TopologyRejected("OWNED_SAMPLE_REQUIRED")
                return apply_reviewed_disabled_topology(f, draft, request=request, review=p.review, sample=p.detail)
            if kind == "topology.update":
                return apply_reviewed_topology_update(f, draft, request=request, review=p.review)
            if kind == "transform.configure":
                return apply_reviewed_transform(f, draft, request=request, review=p.review)
            if kind == "governance.create":
                return apply_reviewed_governance(f, draft, request=request, review=p.review)
            if kind == "revision.scalar_rollback":
                return apply_reviewed_scalar_rollback(f, draft, request=request, review=p.review)
            if kind == "fixture.test_delivery":
                self._receiver_proofs.pop(draft.destination_id, None)
                self._receiver_sockets.pop(draft.destination_id, None)
                receipt = send_reviewed_fixture(f, draft, request=request, attempt=p.detail, receiver=p.detail._receiver)
                if p.receiver_socket is None or receipt.send_status != "ADAPTER_COMPLETED":
                    return receipt
                try:
                    proof = observe_owned_syslog_receipt(f, draft, p.detail, receipt, p.receiver_socket, request=request)
                except (TopologyRejected, OSError, ValueError):
                    # Adapter completion remains distinct from receiver
                    # observation; never retry the consumed test send.
                    return receipt
                if len(self._receiver_proofs) >= 16:
                    self._receiver_proofs.clear()
                    self._receiver_sockets.clear()
                self._receiver_proofs[draft.destination_id] = proof
                self._receiver_sockets[draft.destination_id] = p.receiver_socket
                return replace(receipt, receiver_confirmed=True)
            if kind == "deploy":
                return self._deploy(p, request)
            if kind == "run_once":
                return self._run_once(p, request)
            raise TopologyRejected("EFFECT_UNSUPPORTED")

    def _deploy(self, pending, request):
        from app.runtime.control_service import stage_selected_stream_start
        ref, review = pending.draft, pending.detail
        sample = self._sample_for(ref.reference)
        attempt = DeployCommitAttempt(ref.stream_id, pending.operation_id,
            pending.review.fingerprint, request, review.selected_route_ids, review.unselected_route_ids)
        with self._factory.begin() as db:
            self._authorize(request, _paths("deploy", ref))
            checked = recheck_locked_deployment_action(db, self._factory, ref, sample,
                request=request, previous=review, deploy_attempt=attempt)
            self._require_deployment_evidence(checked)
            if checked._scheduled_network_digest is None:
                raise TopologyRejected("RUNTIME_EGRESS_AUTHORITY_UNVERIFIED")
            self._require_owned_receivers(ref, checked)
            stage_selected_stream_start(db, ref.stream_id, expected_updated_at=ref.stream_updated_at,
                route_revisions={r.route_id:r.route_updated_at for r in ref.routes},
                selected_route_ids=checked.selected_route_ids, request=request, attempt=attempt,
                scheduled_network_digest=checked._scheduled_network_digest)
        receipt = read_deploy_commit_receipt(self._factory, attempt)
        if receipt is None:
            raise TopologyRejected("DEPLOY_COMMIT_UNCONFIRMED")
        return receipt

    def _require_owned_receivers(self, ref, review):
        selected = {r.destination_id for r in ref.routes if r.selected}
        if selected != {proof.destination_id for proof in review._receiver_proofs}:
            raise TopologyRejected("RUN_NOW_OWNED_RECEIVERS_REQUIRED")
        for proof in review._receiver_proofs:
            sock = self._receiver_sockets.get(proof.destination_id)
            if self._receiver_proofs.get(proof.destination_id)!=proof:
                raise TopologyRejected("RUN_NOW_OWNED_RECEIVER_CHANGED")
            require_owned_receiver_socket(OwnedFixtureReceiver(proof.destination_type,proof.receiver_port),sock)

    def _run_once(self, pending, request):
        from app.runners.stream_runner import StreamRunner
        from app.pollers.http_poller import HttpPoller
        from app.runners.stream_runner_db import SessionLocal as runtime_factory
        from app.runtime.router import _run_now_slots
        ref, review = pending.draft, pending.detail
        # Runtime owns its own short DB sessions. Never dispatch against a
        # different engine from the reviewed catalog.
        if self._factory.kw.get("bind") is not runtime_factory.kw.get("bind"):
            raise TopologyRejected("RUNTIME_DATABASE_CONTEXT_MISMATCH")
        if type(review._run_probe_route) is not ApprovedProbeRoute:
            raise TopologyRejected("RUN_NOW_PROBE_ROUTE_REQUIRED")
        self._require_owned_receivers(ref, review)
        sample = self._sample_for(ref.reference)
        attempt = ManualRunAttempt(ref.stream_id, pending.operation_id,
                                   pending.review.fingerprint, request)
        def load():
            self._authorize(request, _paths("run_once", ref))
            context, checked = capture_reviewed_run_context(self._factory, ref, sample,
                request=request, previous=review, attempt=attempt)
            self._require_deployment_evidence(checked, admitted=True)
            self._require_owned_receivers(ref, checked)
            return context
        if not _run_now_slots.acquire(blocking=False):
            raise TopologyRejected("RUN_NOW_CAPACITY")
        try:
            with self._factory() as db:
                outcome = StreamRunner(poller=HttpPoller(approved_probe_route=review._run_probe_route,
                    approved_numeric_query=review._runtime_probe.numeric_query)).run(
                    {"id":ref.stream_id}, db=db,
                    context_loader=load, manual_attempt=attempt)
            if outcome.get("outcome") not in ("completed", "no_events"):
                raise TopologyRejected("RUN_NOW_OUTCOME_UNCONFIRMED")
        finally:
            _run_now_slots.release()
        return read_only_review(self._factory, lambda db: read_manual_run_evidence(db, attempt))

    def execute_approved(self, kind, draft, *, request):
        """Existing tool families lack a fingerprint argument; match the one pending exact draft."""
        with self._lock:
            if self._pending is None:
                raise TopologyRejected("PRODUCT_REVIEW_UNAVAILABLE_OR_CHANGED")
            return self.execute(kind, draft, self._pending.review.fingerprint, request=request)

    def select_records(self, reference, selection: RecordSelection, *, request):
        with self._lock:
            self._authorize(request, _reference_paths(reference))
            with self._factory() as db:
                return self._sample_for(reference).select(db, selection)

    def plan_checkpoint(self, reference, selection: RecordSelection, choice: EventCheckpointChoice, *, request):
        with self._lock:
            self._authorize(request, _reference_paths(reference))
            with self._factory() as db:
                return confirm_event_checkpoint(db, self._sample_for(reference), selection, choice)

    def preview(self, ref: SavedRoutePreviewReference, *, request):
        if type(ref) is not SavedRoutePreviewReference:
            raise TopologyRejected("PREVIEW_REFERENCE_REQUIRED")
        with self._lock:
            self._authorize(request, _reference_paths(ref.reference) + [
                ("GET", f"/streams/{ref.stream_id}"), ("GET", f"/routes/{ref.route_id}"),
                ("GET", f"/destinations/{ref.destination_id}"), ("POST", "/runtime/preview/e2e-draft")])
            sample = self._sample_for(ref.reference)
            with self._factory() as db:
                stream = db.get(Stream, ref.stream_id)
                if (stream is None or as_utc(stream.updated_at) != ref.stream_updated_at
                        or (stream.config_json or {}).get("endpoint") != sample._draft.endpoint):
                    raise TopologyRejected("PREVIEW_SAMPLE_CONTEXT_MISMATCH")
            result = preview_saved_route(self._factory, ref, _bounded_payload(sample._result))
            with self._factory() as db:
                sample._check(db)
            return result

    def read_rollback(self, draft, fingerprint, *, request):
        draft = self._draft("revision.scalar_rollback", draft)
        self._authorize(request, [("GET", f"/streams/{draft.stream_id}"), ("GET", "/admin/config-versions")])
        return read_scalar_rollback_receipt_by_reference(self._factory, draft, request=request, fingerprint=fingerprint)

    def read_deploy(self, ref, operation_id, fingerprint, *, request):
        ref = self._draft("deploy", ref)
        self._authorize(request, [("GET", f"/streams/{ref.stream_id}")] +
            [("GET", f"/routes/{r.route_id}") for r in ref.routes])
        attempt = DeployCommitAttempt(ref.stream_id, operation_id, fingerprint, request,
            tuple(sorted(r.route_id for r in ref.routes if r.selected)),
            tuple(sorted(r.route_id for r in ref.routes if not r.selected)))
        return read_deploy_commit_receipt(self._factory, attempt)

    def read_run(self, stream_id, operation_id, fingerprint, *, request):
        attempt = ManualRunAttempt(stream_id, operation_id, fingerprint, self._authorize(request, []))
        self._authority.authorize_runtime_read(self._session.identity, "runtime_logs", stream_id)
        return read_only_review(self._factory, lambda db: read_manual_run_evidence(db, attempt))
