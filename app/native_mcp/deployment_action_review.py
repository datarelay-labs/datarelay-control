"""Internal revision-bound deployment impact review; never executes a run."""
from copy import deepcopy
from dataclasses import dataclass, replace
import hashlib
import json

from pydantic import AwareDatetime
from sqlalchemy import select, text

from app.checkpoints.models import Checkpoint
from app.connectors.models import Connector
from app.destinations.models import Destination
from app.enrichments.models import Enrichment
from app.mappings.models import Mapping
from app.native_mcp.governance_plan import GLOBAL_MODELS, ROUTE_MODELS, _check_transform, _inventory
from app.native_mcp.topology_transaction import _lock_rows
from app.route_transform.models import RouteMapping, RouteEnrichment
from app.sources.models import Source
from app.streams.models import Stream

from app.checkpoints.repository import get_checkpoint_by_stream_id
from app.config_concurrency import as_utc
from app.connectors.source_reference import PositiveId
from app.native_mcp.configuration_review import (
    ConfigurationReview, FieldChange, _canonical, build_review, read_only_review,
    verify_review, _actor,
)
from app.native_mcp.deployment_evidence import DeploymentEvidence, _evaluate
from app.native_mcp.deployment_preflight import DeploymentReference
from app.native_mcp.discovery_analysis import _bounded_payload
from app.native_mcp.discovery_session import BoundDiscoverySample
from app.native_mcp.topology_plan import DraftModel, TopologyRejected
from app.http.bounded_probe import ApprovedProbeRoute
from app.native_mcp.runtime_source_probe import RuntimeSourceProbeEvidence, verify_runtime_source_probe
from app.native_mcp.test_delivery import ObservedFixtureReceipt, verify_observed_fixture_receipt
from app.routes.models import Route
from app.runtime.scheduled_network import configured_profile, ScheduledNetworkRejected
from app.connectors.source_reference import load_current_http_source_snapshot
from app.http.shared_request_builder import merge_saved_http_source_config


class CheckpointReference(DraftModel):
    checkpoint_id: PositiveId
    updated_at: AwareDatetime


_CHECKPOINT_UNSPECIFIED = object()


@dataclass(frozen=True, repr=False)
class DeploymentActionReview:
    review: ConfigurationReview
    evidence: DeploymentEvidence
    blockers: tuple[str, ...]
    operation: str
    stream_id: int
    selected_route_ids: tuple[int, ...]
    unselected_route_ids: tuple[int, ...]
    checkpoint: CheckpointReference | None
    requires_fresh_run_now_review: bool = True
    executable: bool = False
    activated: bool = False
    delivery_performed: bool = False
    checkpoint_advanced: bool = False
    persisted: bool = False
    _runtime_probe: RuntimeSourceProbeEvidence | None = None
    _receiver_proofs: tuple[ObservedFixtureReceipt, ...] = ()
    _run_probe_route: ApprovedProbeRoute | None = None
    _scheduled_network_digest: str | None = None


def _prepare(db, ref, sample, operation, expected_checkpoint, *, runtime_probe=None, receiver_proofs=(), actor=None, run_probe_route=None):
    checkpoint = get_checkpoint_by_stream_id(db, ref.stream_id)
    observed = (CheckpointReference(checkpoint_id=checkpoint.id,
                                    updated_at=as_utc(checkpoint.updated_at))
                if checkpoint is not None else None)
    if expected_checkpoint is not _CHECKPOINT_UNSPECIFIED and observed != expected_checkpoint:
        raise TopologyRejected("CHECKPOINT_REFERENCE_STALE")
    evidence = _evaluate(db, ref, sample, run_once=operation == "run_once")
    pending = list(evidence.unverified_evidence)
    if run_probe_route is not None and (
            operation != "run_once" or type(run_probe_route) is not ApprovedProbeRoute
            or type(runtime_probe) is not RuntimeSourceProbeEvidence
            or runtime_probe.route_digest != hashlib.sha256(_canonical(run_probe_route)).hexdigest()):
        raise TopologyRejected("RUN_NOW_PROBE_ROUTE_CONTEXT_MISMATCH")
    if runtime_probe is not None:
        verify_runtime_source_probe(db, ref, sample, runtime_probe, run_once=operation == "run_once")
        pending.remove("RUNTIME_SOURCE_REQUEST_UNVERIFIED")
        pending.remove("SYNC_POSITION_UNVERIFIED")
        # A bounded one-request observation is not the scheduler's ongoing
        # egress authority, or permission to issue a second Runtime request.
        if run_probe_route is None:
            pending.append("RUNTIME_EGRESS_AUTHORITY_UNVERIFIED")
    selected_destinations = {r.destination_id:r.destination_updated_at for r in ref.routes if r.selected}
    confirmed = set()
    for proof in receiver_proofs:
        if (type(proof) is not ObservedFixtureReceipt
                or proof.destination_id not in selected_destinations or proof.destination_id in confirmed):
            raise TopologyRejected("RECEIVER_OBSERVATION_CONTEXT_MISMATCH")
        verify_observed_fixture_receipt(db, proof, destination_id=proof.destination_id,
            destination_updated_at=selected_destinations[proof.destination_id], actor=actor)
        confirmed.add(proof.destination_id)
    if confirmed and confirmed == set(selected_destinations):
        pending.remove("DESTINATION_RECEIPT_UNVERIFIED")
    scheduled_digest = None
    if operation == "deploy" and runtime_probe is not None and confirmed == set(selected_destinations):
        try:
            profile = configured_profile(ref.stream_id)
            if profile is not None:
                if (profile.connector_id != ref.reference.connector_id
                        or profile.source_id != ref.reference.source_id
                        or runtime_probe.route_digest != hashlib.sha256(_canonical(profile.source)).hexdigest()
                        or {r[0] for r in profile.routes} != {r.route_id for r in ref.routes if r.selected}):
                    raise ScheduledNetworkRejected()
                source = load_current_http_source_snapshot(db, ref.reference)
                profile.require_source(merge_saved_http_source_config(source.config_json, source.auth_json),
                    db.get(Stream,ref.stream_id).config_json,
                    checkpoint.checkpoint_value_json if checkpoint is not None else None,
                    source_updated_at=ref.reference.source_updated_at)
                for r in ref.routes:
                    if r.selected:
                        dest = db.get(Destination,r.destination_id)
                        profile.require_destination(r.route_id,dest.destination_type,dest.config_json,
                                                    destination_id=dest.id)
                scheduled_digest = profile.fingerprint
                pending.remove("RUNTIME_EGRESS_AUTHORITY_UNVERIFIED")
        except ScheduledNetworkRejected:
            # An invalid server-owned policy is a blocker, not a fallback.
            pass
    evidence = replace(evidence, unverified_evidence=tuple(pending),
        runtime_source_probe_verified=runtime_probe is not None,
        sync_position_verified=runtime_probe is not None,
        receiver_confirmed_destination_ids=tuple(sorted(confirmed)))
    # Bind the position without retaining its raw value.
    position = None if checkpoint is None else {
        "reference": observed,
        "type": checkpoint.checkpoint_type,
        "digest": hashlib.sha256(_canonical(checkpoint.checkpoint_value_json)).hexdigest(),
    }
    changes = []
    blockers = list(evidence.unverified_evidence)
    for route in evidence.configuration.routes:
        if not route.selected:
            continue
        if not route.destination_enabled:
            blockers.append("DESTINATION_ENABLEMENT_REVIEW_REQUIRED")
        if operation == "deploy":
            changes.extend((
                FieldChange("ROUTE", route.route_id, "enabled", False, True),
                FieldChange("ROUTE", route.route_id, "status", "DISABLED", "ENABLED"),
            ))
            if db.get(Route, route.route_id).disable_reason is not None:
                blockers.append("ROUTE_DISABLE_REASON_REVIEW_REQUIRED")
    if operation == "deploy":
        changes.extend((
            FieldChange("STREAM", ref.stream_id, "enabled", False, True),
            FieldChange("STREAM", ref.stream_id, "status", "STOPPED", "RUNNING"),
        ))
    else:
        blockers.append("RUN_NOW_DISPATCH_ADMISSION_UNVERIFIED")
    blockers = tuple(dict.fromkeys(blockers))
    # Bind exact server-owned sample content and expiry, not just its counts.
    sample_digest = hashlib.sha256(json.dumps(
        _bounded_payload(sample._result), sort_keys=True, separators=(",", ":"),
        ensure_ascii=True, allow_nan=False,
    ).encode("ascii")).hexdigest()
    selected = tuple(sorted(r.route_id for r in ref.routes if r.selected))
    unselected = tuple(sorted(r.route_id for r in ref.routes if not r.selected))
    prepared = {"operation": operation, "evidence": evidence, "checkpoint": position,
                "selected": selected, "unselected": unselected,
                "sample_digest": sample_digest, "sample_expires_at": sample._expires_at,
                "blockers": blockers, "requires_fresh_run_now_review": operation == "deploy",
                "runtime_probe": runtime_probe, "receiver_proofs": receiver_proofs,
                "run_probe_route": run_probe_route, "scheduled_network_digest": scheduled_digest}
    return evidence, blockers, prepared, tuple(changes), observed


def review_deployment_action(factory, ref, sample, *, request, previous=None,
                             operation="deploy", checkpoint=_CHECKPOINT_UNSPECIFIED,
                             runtime_probe=None, receiver_proofs=(), run_probe_route=None):
    """Review or recheck the same intent within one read-only catalog snapshot.

    A successful recheck is not authorization and is not a lock held across
    future runtime execution. A future executor must revalidate in its actual
    transaction and separately establish receiver, source and approval proof.
    """
    if type(ref) is not DeploymentReference or type(sample) is not BoundDiscoverySample:
        raise TopologyRejected("DEPLOYMENT_EVIDENCE_REQUIRED")
    if type(operation) is not str or operation not in ("deploy", "run_once"):
        raise TopologyRejected("DEPLOYMENT_OPERATION_INVALID")
    if operation == "run_once" and checkpoint is _CHECKPOINT_UNSPECIFIED:
        raise TopologyRejected("CHECKPOINT_REFERENCE_REQUIRED")
    try:
        if checkpoint is not _CHECKPOINT_UNSPECIFIED and checkpoint is not None:
            if type(checkpoint) is not CheckpointReference:
                raise TopologyRejected("CHECKPOINT_REFERENCE_REQUIRED")
            checkpoint = CheckpointReference.model_validate(checkpoint.model_dump())
        ref = DeploymentReference.model_validate(ref.model_dump())
        sample = replace(sample, _result=deepcopy(sample._result))

        def run(db):
            evidence, blockers, prepared, changes, observed = _prepare(
                db, ref, sample, operation, checkpoint, runtime_probe=runtime_probe,
                receiver_proofs=receiver_proofs, actor=_actor(request), run_probe_route=run_probe_route)
            if previous is not None:
                if type(previous) is not DeploymentActionReview:
                    raise TopologyRejected("REVIEW_CONTEXT_MISMATCH")
                verify_review(factory, previous.review, "deployment", ref,
                              prepared, changes, request)
            review = build_review(factory, "deployment", ref, prepared, changes, request)
            return DeploymentActionReview(
                review, evidence, blockers, operation, ref.stream_id,
                prepared["selected"], prepared["unselected"], observed,
                requires_fresh_run_now_review=operation == "deploy",
                _runtime_probe=runtime_probe, _receiver_proofs=receiver_proofs, _run_probe_route=run_probe_route,
                _scheduled_network_digest=prepared["scheduled_network_digest"])

        return read_only_review(factory, run)
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("DEPLOYMENT_ACTION_REVIEW_REJECTED") from None


def recheck_locked_deployment_action(db, factory, ref, sample, *, request, previous, deploy_attempt=None):
    """Recheck review inside a fresh caller-owned PostgreSQL transaction.

    Hold catalog row locks until the caller completes its transaction.
    No approval, runtime ownership, activation or execution is inferred.
    The caller must roll back on rejection; never use this across I/O.
    """
    if (type(previous) is not DeploymentActionReview or type(ref) is not DeploymentReference
            or type(sample) is not BoundDiscoverySample
            or previous.review._factory is not factory):
        raise TopologyRejected("REVIEW_CONTEXT_MISMATCH")
    if db.get_bind().dialect.name != "postgresql":
        raise TopologyRejected("POSTGRESQL_TRANSACTION_REQUIRED")
    if db.new or db.dirty or db.deleted:
        raise TopologyRejected("CLEAN_DEPLOYMENT_TRANSACTION_REQUIRED")
    ref = DeploymentReference.model_validate(ref.model_dump())
    sample = replace(sample, _result=deepcopy(sample._result))
    try:
        with db.no_autoflush:
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            # Match the existing topology/governance lock ordering. Parent
            # FOR UPDATE also serializes FK-dependent inserts.
            _lock_rows(db, Connector.__table__, [ref.reference.connector_id])
            _lock_rows(db, Source.__table__, [ref.reference.source_id])
            _lock_rows(db, Stream.__table__, [ref.stream_id])
            _lock_rows(db, Destination.__table__, [r.destination_id for r in ref.routes])
            _lock_rows(db, Route.__table__, [r.route_id for r in ref.routes])
            _check_transform(db, Mapping, Enrichment, "stream_id", ref.stream_id, ref.transform, True)
            _inventory(db, GLOBAL_MODELS, "stream_id", ref.stream_id, ref.rules, True)
            for r in sorted(ref.routes, key=lambda r: r.route_id):
                _check_transform(db, RouteMapping, RouteEnrichment, "route_id", r.route_id, r.transform, True)
                _inventory(db, ROUTE_MODELS, "route_id", r.route_id, r.rules, True)
            db.execute(select(Checkpoint.id).where(Checkpoint.stream_id == ref.stream_id)
                       .with_for_update()).all()
            # Do not use stale ORM identity-map state from a prior read.
            db.expire_all()
            evidence, blockers, prepared, changes, observed = _prepare(
                db, ref, sample, previous.operation, previous.checkpoint,
                runtime_probe=previous._runtime_probe, receiver_proofs=previous._receiver_proofs, actor=_actor(request),
                run_probe_route=previous._run_probe_route)
            verify_review(factory, previous.review, "deployment", ref, prepared, changes, request)
            if deploy_attempt is not None:
                from app.runtime.deploy_commit import DeployCommitAttempt
                if (type(deploy_attempt) is not DeployCommitAttempt
                        or previous.operation != "deploy"
                        or deploy_attempt.stream_id != ref.stream_id
                        or deploy_attempt.selected_route_ids != prepared["selected"]
                        or deploy_attempt.unselected_route_ids != prepared["unselected"]
                        or deploy_attempt.review_fingerprint != previous.review.fingerprint
                        or deploy_attempt.actor() != previous.review._actor
                        or deploy_attempt.request is not request):
                    raise TopologyRejected("DEPLOY_COMMIT_CONTEXT_MISMATCH")
            return DeploymentActionReview(previous.review, evidence, blockers, previous.operation,
                ref.stream_id, prepared["selected"], prepared["unselected"], observed,
                requires_fresh_run_now_review=previous.operation == "deploy",
                _runtime_probe=previous._runtime_probe, _receiver_proofs=previous._receiver_proofs,
                _run_probe_route=previous._run_probe_route,
                _scheduled_network_digest=prepared["scheduled_network_digest"])
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("DEPLOYMENT_LOCKED_RECHECK_REJECTED") from None


def capture_reviewed_run_context(factory, ref, sample, *, request, previous, attempt=None):
    """Capture the exact reviewed runtime snapshot inside admitted ownership.

    Evidence only: returned blockers remain authoritative. This function is
    not an execution grant; callers must not dispatch with unresolved blockers.
    Catalog locks end before external I/O.
    """
    from app.runners.stream_loader import load_stream_context
    from app.runners.stream_runner import StreamRunner
    from app.runtime.manual_run_attempt import ManualRunAttempt

    if (type(previous) is not DeploymentActionReview or previous.operation != "run_once"
            or type(ref) is not DeploymentReference
            or not StreamRunner.is_loading_admitted_context(ref.stream_id)):
        raise TopologyRejected("RUN_NOW_ADMISSION_REQUIRED")
    with factory.begin() as db:
        checked = recheck_locked_deployment_action(db, factory, ref, sample,
                                                   request=request, previous=previous)
        if attempt is not None and (
                type(attempt) is not ManualRunAttempt or attempt.stream_id != checked.stream_id
                or attempt.review_fingerprint != checked.review.fingerprint
                or attempt.actor() != checked.review._actor):
            raise TopologyRejected("RUN_NOW_ATTEMPT_CONTEXT_MISMATCH")
        context = load_stream_context(db, ref.stream_id, require_enabled_stream=False)
        if tuple(sorted(r["id"] for r in context.routes)) != checked.selected_route_ids:
            raise TopologyRejected("RUN_NOW_ROUTE_SELECTION_MISMATCH")
        if context.checkpoint is None:
            context.checkpoint = {"type": "CUSTOM_FIELD", "value": None}
        # Execution reads the detached runtime payload and checkpoint, not ORM
        # rows. Copy them while the reviewed catalog transaction still owns locks.
        context.stream = deepcopy(context.stream)
        context.routes = context.stream["routes"]
        context.checkpoint = deepcopy(context.checkpoint)
        context.mapping = deepcopy(context.mapping)
        context.enrichment = deepcopy(context.enrichment)
        return context, checked
