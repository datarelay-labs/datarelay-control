"""Actual bounded Runtime poller qualification, not ongoing egress authority.

Static full-poll and verified initial exclusive numeric cursor HTTP GET
with a bound source sample are supported.
A trusted host must supply an independently authorized one-request route.
No checkpoint, Stream, Route, delivery or scheduler state is modified.
"""
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from time import monotonic

from app.checkpoints.repository import get_checkpoint_by_stream_id
from app.config_concurrency import as_utc
from app.connectors.source_reference import load_current_http_source_snapshot
from app.http.bounded_probe import ApprovedProbeRoute
from app.http.shared_request_builder import merge_saved_http_source_config
from app.native_mcp.configuration_review import _canonical, read_only_review
from app.native_mcp.deployment_preflight import DeploymentReference, _preflight
from app.native_mcp.discovery_analysis import _bounded_payload
from app.native_mcp.discovery_session import BoundDiscoverySample
from app.native_mcp.source_request_evidence import compare_static_source_request
from app.native_mcp.topology_plan import TopologyRejected
from app.pollers.http_poller import HttpPoller
from app.runtime.dataplane import extract_events
from app.runtime.incremental_fetch import parse_incremental_fetch_config
from app.runtime.numeric_cursor import numeric_cursor
from app.native_mcp.vendor_cursor import verified_cursor_config
from app.native_mcp.discovery_session import EventCheckpointChoice
from app.native_mcp.discovery_analysis import RecordSelection
from app.streams.models import Stream

EVIDENCE_TTL = 120


def _digest(value):
    return sha256(_canonical(value)).hexdigest()


@dataclass(frozen=True, repr=False)
class RuntimeSourceProbeEvidence:
    reference_digest: str
    context_digest: str
    sample_digest: str
    route_digest: str
    record_count: int
    _expires_at: float
    # This is evidence of one actual Runtime poller request and its
    # static request position, not authorization for a future poll.
    profile: str = "STATIC_FULL_POLL"
    request_observed: bool = True
    sync_position_verified: bool = True
    persisted: bool = False
    numeric_query: tuple[str,int] | None = None


def _capture(db, ref, sample, *, run_once=False):
    if type(ref) is not DeploymentReference or type(sample) is not BoundDiscoverySample:
        raise TopologyRejected("RUNTIME_SOURCE_PROBE_CONTEXT_REQUIRED")
    sample._check(db)
    if not _preflight(db, ref, run_once=run_once).configuration_checks_passed:
        raise TopologyRejected("RUNTIME_SOURCE_PROBE_CONFIGURATION_REQUIRED")
    stream = db.get(Stream, ref.stream_id)
    cfg = deepcopy(stream.config_json)
    source = load_current_http_source_snapshot(db, ref.reference)
    cp = get_checkpoint_by_stream_id(db, stream.id)
    value = None if cp is None else deepcopy(cp.checkpoint_value_json)
    numeric = numeric_cursor(cfg)
    if numeric is None:
        if (parse_incremental_fetch_config(cfg).framework_enabled
                or cp is not None and (cp.checkpoint_type != "CUSTOM_FIELD"
                    or type(value) is not dict or set(value) != {"last_success_event"}
                    or type(value["last_success_event"]) is not dict)):
            raise TopologyRejected("SYNC_POSITION_PROFILE_UNSUPPORTED")
        parity = compare_static_source_request(source, cfg, value, sample._result)
        if not (parity.static_plan_matched and parity.checkpoint_independent_request):
            raise TopologyRejected("RUNTIME_SOURCE_PROBE_PLAN_MISMATCH")
    else:
        # First activation only. Resuming a previously advanced vendor
        # cursor needs a fresh position-bound discovery contract.
        if cp is not None:
            raise TopologyRejected("VENDOR_CURSOR_INITIAL_POSITION_REQUIRED")
        expected=verified_cursor_config(db,sample,RecordSelection(
            event_array_path=cfg["event_array_path"],event_root_path=cfg.get("event_root_path") or "$"),
            EventCheckpointChoice(field_path=numeric.field_path,strategy="cursor",
                                  request_parameter=numeric.parameter,vendor_ordering_confirmed=True))
        if any(cfg.get(key)!=val for key,val in expected.items()):
            raise TopologyRejected("VENDOR_CURSOR_CONTEXT_CHANGED")
    if sample._draft.endpoint != cfg.get("endpoint") or sample._draft.reference != ref.reference:
        raise TopologyRejected("RUNTIME_SOURCE_PROBE_PLAN_MISMATCH")
    context = {"source":source, "stream":cfg, "position":None if cp is None else
        {"id":cp.id, "type":cp.checkpoint_type, "updated_at":as_utc(cp.updated_at), "value":value}}
    return _digest(context), merge_saved_http_source_config(source.config_json, source.auth_json), cfg, value


def probe_runtime_source(factory, ref, sample, approved_route, *, expected_context_digest, run_once=False):
    """Perform one actual bounded request outside the catalog transaction."""
    if type(approved_route) is not ApprovedProbeRoute:
        raise TopologyRejected("APPROVED_PROBE_ROUTE_REQUIRED")
    before, source, cfg, position = read_only_review(factory, lambda db:
        _capture(db, ref, sample, run_once=run_once))
    if before != expected_context_digest:
        raise TopologyRejected("RUNTIME_SOURCE_PROBE_CONTEXT_CHANGED")
    numeric = numeric_cursor(cfg)
    query = numeric.query(position) if numeric is not None else None
    if numeric is not None and sample._cursor_proof.route_digest != _digest(approved_route):
        raise TopologyRejected("VENDOR_CURSOR_ROUTE_CHANGED")
    raw = HttpPoller(approved_probe_route=approved_route,approved_numeric_query=query).fetch(source,cfg,position)
    # Only exact sample parity is eligible here. If the source changes or
    # display masking changes content, refresh review rather than assume
    # that a different response was evaluated by the saved pipeline.
    payload = _bounded_payload(sample._result)
    if raw != payload or _digest(raw) != _digest(payload):
        raise TopologyRejected("RUNTIME_SOURCE_SAMPLE_CHANGED")
    events = extract_events(raw, cfg["event_array_path"], cfg.get("event_root_path") or None)
    if not events or any(type(event) is not dict for event in events):
        raise TopologyRejected("RUNTIME_SOURCE_RECORD_SELECTION_MISMATCH")
    after, *_ = read_only_review(factory, lambda db: _capture(db, ref, sample, run_once=run_once))
    if before != after:
        raise TopologyRejected("RUNTIME_SOURCE_PROBE_CONTEXT_CHANGED")
    return RuntimeSourceProbeEvidence(_digest(ref), before, _digest(payload), _digest(approved_route), len(events),
        min(sample._expires_at, monotonic() + EVIDENCE_TTL),
        profile="EXCLUSIVE_NUMERIC_CURSOR" if numeric is not None else "STATIC_FULL_POLL", numeric_query=query)


def verify_runtime_source_probe(db, ref, sample, proof, *, run_once=False):
    if (type(proof) is not RuntimeSourceProbeEvidence
            or monotonic() >= proof._expires_at or proof.reference_digest != _digest(ref)
            or proof.sample_digest != _digest(_bounded_payload(sample._result))):
        raise TopologyRejected("RUNTIME_SOURCE_PROBE_STALE")
    current, *_ = _capture(db, ref, sample, run_once=run_once)
    if current != proof.context_digest:
        raise TopologyRejected("RUNTIME_SOURCE_PROBE_CONTEXT_CHANGED")
    return proof
