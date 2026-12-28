"""Evaluate saved deployment configuration with existing bound sample evidence.

One read-only catalog snapshot, no source re-fetch, delivery or activation.
The trusted caller owns the existing Discovery sample. The result is internal
evidence for review, not an approval or future execution token.
"""
from dataclasses import dataclass, replace
from copy import deepcopy

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.checkpoints.repository import get_checkpoint_by_stream_id
from app.connectors.source_reference import load_current_http_source_snapshot
from app.enrichments.models import Enrichment
from app.mappings.models import Mapping
from app.native_mcp.configuration_review import read_only_review
from app.native_mcp.deployment_preflight import DeploymentReference, DeploymentPreflight, _preflight
from app.native_mcp.discovery_analysis import RecordSelection, _bounded_payload, _member
from app.native_mcp.discovery_session import BoundDiscoverySample
from app.native_mcp.source_request_evidence import SourceRequestEvidence, compare_static_source_request
from app.native_mcp.topology_plan import TopologyRejected
from app.native_mcp.transform_plan import _basic_mapping, _basic_enrichment
from app.route_transform.models import RouteMapping, RouteEnrichment
from app.runtime.dataplane import extract_events
from app.runtime.preview_service import run_e2e_draft_preview
from app.runtime.schemas import E2EDraftPreviewRequest
from app.streams.models import Stream

MAX_PREVIEW_EVENTS = 10
# Initial profile only. Unknown request or execution options require review.
_SUPPORTED_STREAM_KEYS = frozenset({
    "method", "endpoint", "event_array_path", "event_root_path", "pagination", "union_schema",
})


@dataclass(frozen=True)
class RouteEvidence:
    route_id: int
    destination_id: int
    evaluated_events: int
    formatted_messages: int
    preview_issue_count: int
    policy_allows_delivery: bool
    evaluation_passed: bool


@dataclass(frozen=True)
class DeploymentEvidence:
    configuration: DeploymentPreflight
    sample_records: int
    source_reference_and_endpoint_matched: bool
    record_selection_verified: bool
    routes: tuple[RouteEvidence, ...]
    unverified_evidence: tuple[str, ...]
    source_request: SourceRequestEvidence
    deployment_ready: bool = False
    activated: bool = False
    delivery_performed: bool = False
    checkpoint_advanced: bool = False
    persisted: bool = False
    runtime_source_probe_verified: bool = False
    sync_position_verified: bool = False
    receiver_confirmed_destination_ids: tuple[int, ...] = ()


def _row(db, model, column, key):
    return db.execute(select(model).where(column == key)).scalar_one_or_none()


def _check_basic_transform(db, ref):
    for choice in ref.routes:
        if not choice.selected:
            continue
        mapping = _row(db, RouteMapping, RouteMapping.route_id, choice.route_id)
        enrichment = _row(db, RouteEnrichment, RouteEnrichment.route_id, choice.route_id)
        if mapping is not None:
            _basic_mapping(mapping.field_mappings_json)
        if enrichment is not None:
            _basic_enrichment(enrichment.enrichment_json)
    gm = _row(db, Mapping, Mapping.stream_id, ref.stream_id)
    ge = _row(db, Enrichment, Enrichment.stream_id, ref.stream_id)
    if gm is None:
        raise TopologyRejected("SAVED_MAPPING_REQUIRED")
    _basic_mapping(gm.field_mappings_json)
    if ge is not None:
        _basic_enrichment(ge.enrichment_json)
    return gm


def _evaluate(db, ref, sample, *, run_once=False):
    preflight = _preflight(db, ref, run_once=run_once)
    if not preflight.configuration_checks_passed:
        raise TopologyRejected("DEPLOYMENT_CONFIGURATION_REVIEW_REQUIRED")
    stream = db.get(Stream, ref.stream_id)
    config = stream.config_json
    from app.runtime.numeric_cursor import numeric_cursor
    from app.native_mcp.vendor_cursor import verified_cursor_config
    from app.native_mcp.discovery_session import EventCheckpointChoice
    numeric = numeric_cursor(config)
    if numeric is None:
        if (set(config) - _SUPPORTED_STREAM_KEYS
                or config.get("pagination", {"type": "none"}) != {"type": "none"}):
            raise TopologyRejected("RUNTIME_REQUEST_REVIEW_REQUIRED")
    else:
        if set(config) - (_SUPPORTED_STREAM_KEYS | {"incremental_fetch","params"}):
            raise TopologyRejected("RUNTIME_REQUEST_REVIEW_REQUIRED")
        selection=RecordSelection(event_array_path=config["event_array_path"],
            event_root_path=config.get("event_root_path") or "$")
        expected=verified_cursor_config(db,sample,selection,EventCheckpointChoice(
            field_path=numeric.field_path,strategy="cursor",request_parameter=numeric.parameter,
            vendor_ordering_confirmed=True))
        if any(config.get(key)!=val for key,val in expected.items()):
            raise TopologyRejected("VENDOR_CURSOR_CONTEXT_CHANGED")
    if sample._draft.reference != ref.reference or sample._draft.endpoint != config.get("endpoint"):
        raise TopologyRejected("DEPLOYMENT_SAMPLE_MISMATCH")

    gm = _check_basic_transform(db, ref)
    array = gm.event_array_path
    root = gm.event_root_path or "$"
    if ("event_array_path" in config and config["event_array_path"] != array
            or "event_root_path" in config and (config["event_root_path"] or "$") != root):
        raise TopologyRejected("RECORD_SELECTION_MISMATCH")
    selection = RecordSelection(event_array_path=array, event_root_path=root)
    selected = sample.select(db, selection)
    if not selected.sample_target_met or not selected.field_counts_complete:
        raise TopologyRejected("DISCOVERY_EVIDENCE_INCOMPLETE")
    payload = _bounded_payload(sample._result)
    records = _member(payload, array)
    explicit = [_member(record, root) for record in records]
    extracted = extract_events(payload, array, gm.event_root_path)
    if explicit != extracted or any(type(e) is not dict for e in explicit):
        raise TopologyRejected("RECORD_SELECTION_MISMATCH")

    results = []
    for choice in sorted(ref.routes, key=lambda r: r.route_id):
        if not choice.selected:
            continue
        sample._check(db)
        preview = run_e2e_draft_preview(E2EDraftPreviewRequest(
            payload=payload, stream_id=ref.stream_id, route_id=choice.route_id,
            event_array_path=array, event_root_path=gm.event_root_path,
            max_events=MAX_PREVIEW_EVENTS), db=db, include_disabled_route=True)
        if (preview.configuration_state != "saved" or preview.stream_id != ref.stream_id
                or preview.route_id != choice.route_id or preview.destination_id != choice.destination_id
                or preview.input_event_count != len(explicit)
                or preview.preview_event_count != min(MAX_PREVIEW_EVENTS, len(explicit))
                or preview.delivery_allowed is None):
            raise TopologyRejected("PIPELINE_EVIDENCE_MISMATCH")
        results.append(RouteEvidence(choice.route_id, choice.destination_id,
            preview.preview_event_count, len(preview.preview_messages),
            preview.preview_issue_count, preview.delivery_allowed,
            preview.preview_issue_count == 0 and not preview.preview_issues_truncated
            and ((preview.delivery_allowed and bool(preview.preview_messages))
                 or (not preview.delivery_allowed and not preview.preview_messages))))
    sample._check(db)
    # The observed sample is not proof that the future poller request/auth,
    # incremental window, delivery receiver or approval are current.
    pending = ["RUNTIME_SOURCE_REQUEST_UNVERIFIED", "SYNC_POSITION_UNVERIFIED",
               "DESTINATION_RECEIPT_UNVERIFIED", "EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED"]
    if not all(r.evaluation_passed for r in results):
        pending.append("PIPELINE_REVIEW_REQUIRED")
    position = get_checkpoint_by_stream_id(db, ref.stream_id)
    source_request = compare_static_source_request(
        load_current_http_source_snapshot(db, ref.reference), config,
        position.checkpoint_value_json if position is not None else None, sample._result)
    sample._check(db)
    return DeploymentEvidence(preflight, selected.total_events, True, True,
                              tuple(results), tuple(pending), source_request)


def evaluate_deployment_evidence(factory: sessionmaker, ref: DeploymentReference,
                                 sample: BoundDiscoverySample) -> DeploymentEvidence:
    if type(ref) is not DeploymentReference or type(sample) is not BoundDiscoverySample:
        raise TopologyRejected("DEPLOYMENT_EVIDENCE_REQUIRED")
    try:
        ref = DeploymentReference.model_validate(ref.model_dump())
        # Retain one immutable-in-practice sample snapshot throughout this
        # invocation; the original sample expiration is not refreshed.
        sample = replace(sample, _result=deepcopy(sample._result))
        return read_only_review(factory, lambda db: _evaluate(db, ref, sample))
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("DEPLOYMENT_EVIDENCE_REJECTED") from None
