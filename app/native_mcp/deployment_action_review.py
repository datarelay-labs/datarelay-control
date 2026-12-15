"""Internal revision-bound deployment impact review; never executes a run."""
from copy import deepcopy
from dataclasses import dataclass, replace
import hashlib
import json

from app.checkpoints.repository import get_checkpoint_by_stream_id
from app.native_mcp.configuration_review import (
    ConfigurationReview, FieldChange, build_review, read_only_review,
    verify_review,
)
from app.native_mcp.deployment_evidence import DeploymentEvidence, _evaluate
from app.native_mcp.deployment_preflight import DeploymentReference
from app.native_mcp.discovery_analysis import _bounded_payload
from app.native_mcp.discovery_session import BoundDiscoverySample
from app.native_mcp.topology_plan import TopologyRejected


@dataclass(frozen=True, repr=False)
class DeploymentActionReview:
    review: ConfigurationReview
    evidence: DeploymentEvidence
    blockers: tuple[str, ...]
    requires_fresh_run_now_review: bool = True
    executable: bool = False


def _prepare(db, ref, sample):
    evidence = _evaluate(db, ref, sample)
    checkpoint = get_checkpoint_by_stream_id(db, ref.stream_id)
    # Internal review bytes only. Never put the checkpoint value in impact,
    # error messages, or a publicly serialized result.
    position = None if checkpoint is None else {
        "id": checkpoint.id, "updated_at": checkpoint.updated_at,
        "type": checkpoint.checkpoint_type,
        "value": checkpoint.checkpoint_value_json,
    }
    changes = []
    blockers = list(evidence.unverified_evidence)
    for route in evidence.configuration.routes:
        if not route.selected:
            continue
        if not route.destination_enabled:
            blockers.append("DESTINATION_ENABLEMENT_REVIEW_REQUIRED")
        changes.extend((
            FieldChange("ROUTE", route.route_id, "enabled", False, True),
            FieldChange("ROUTE", route.route_id, "status", "DISABLED", "ENABLED"),
        ))
    changes.extend((
        FieldChange("STREAM", ref.stream_id, "enabled", False, True),
        FieldChange("STREAM", ref.stream_id, "status", "STOPPED", "RUNNING"),
    ))
    blockers = tuple(dict.fromkeys(blockers))
    # Bind exact server-owned sample content and expiry, not just its counts.
    sample_digest = hashlib.sha256(json.dumps(
        _bounded_payload(sample._result), sort_keys=True, separators=(",", ":"),
        ensure_ascii=True, allow_nan=False,
    ).encode("ascii")).hexdigest()
    prepared = {"evidence": evidence, "checkpoint": position,
                "sample_digest": sample_digest, "sample_expires_at": sample._expires_at,
                "blockers": blockers, "requires_fresh_run_now_review": True}
    return evidence, blockers, prepared, tuple(changes)


def review_deployment_action(factory, ref, sample, *, request, previous=None):
    """Review or recheck the same intent within one read-only catalog snapshot.

    A successful recheck is not authorization and is not a lock held across
    future runtime execution. A future executor must revalidate in its actual
    transaction and separately establish receiver, source and approval proof.
    """
    if type(ref) is not DeploymentReference or type(sample) is not BoundDiscoverySample:
        raise TopologyRejected("DEPLOYMENT_EVIDENCE_REQUIRED")
    try:
        ref = DeploymentReference.model_validate(ref.model_dump())
        sample = replace(sample, _result=deepcopy(sample._result))

        def run(db):
            evidence, blockers, prepared, changes = _prepare(db, ref, sample)
            if previous is not None:
                if type(previous) is not DeploymentActionReview:
                    raise TopologyRejected("REVIEW_CONTEXT_MISMATCH")
                verify_review(factory, previous.review, "deployment", ref,
                              prepared, changes, request)
            review = build_review(factory, "deployment", ref, prepared, changes, request)
            return DeploymentActionReview(review, evidence, blockers)

        return read_only_review(factory, run)
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("DEPLOYMENT_ACTION_REVIEW_REJECTED") from None
