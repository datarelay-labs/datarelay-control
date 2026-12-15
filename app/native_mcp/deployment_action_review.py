"""Internal revision-bound deployment impact review; never executes a run."""
from copy import deepcopy
from dataclasses import dataclass, replace
import hashlib
import json

from pydantic import AwareDatetime

from app.checkpoints.repository import get_checkpoint_by_stream_id
from app.config_concurrency import as_utc
from app.connectors.source_reference import PositiveId
from app.native_mcp.configuration_review import (
    ConfigurationReview, FieldChange, _canonical, build_review, read_only_review,
    verify_review,
)
from app.native_mcp.deployment_evidence import DeploymentEvidence, _evaluate
from app.native_mcp.deployment_preflight import DeploymentReference
from app.native_mcp.discovery_analysis import _bounded_payload
from app.native_mcp.discovery_session import BoundDiscoverySample
from app.native_mcp.topology_plan import DraftModel, TopologyRejected
from app.routes.models import Route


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


def _prepare(db, ref, sample, operation, expected_checkpoint):
    checkpoint = get_checkpoint_by_stream_id(db, ref.stream_id)
    observed = (CheckpointReference(checkpoint_id=checkpoint.id,
                                    updated_at=as_utc(checkpoint.updated_at))
                if checkpoint is not None else None)
    if expected_checkpoint is not _CHECKPOINT_UNSPECIFIED and observed != expected_checkpoint:
        raise TopologyRejected("CHECKPOINT_REFERENCE_STALE")
    evidence = _evaluate(db, ref, sample, run_once=operation == "run_once")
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
                "blockers": blockers, "requires_fresh_run_now_review": operation == "deploy"}
    return evidence, blockers, prepared, tuple(changes), observed


def review_deployment_action(factory, ref, sample, *, request, previous=None,
                             operation="deploy", checkpoint=_CHECKPOINT_UNSPECIFIED):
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
                db, ref, sample, operation, checkpoint)
            if previous is not None:
                if type(previous) is not DeploymentActionReview:
                    raise TopologyRejected("REVIEW_CONTEXT_MISMATCH")
                verify_review(factory, previous.review, "deployment", ref,
                              prepared, changes, request)
            review = build_review(factory, "deployment", ref, prepared, changes, request)
            return DeploymentActionReview(
                review, evidence, blockers, operation, ref.stream_id,
                prepared["selected"], prepared["unselected"], observed,
                requires_fresh_run_now_review=operation == "deploy")

        return read_only_review(factory, run)
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("DEPLOYMENT_ACTION_REVIEW_REJECTED") from None
