"""Host-owned live vendor cursor observation for disabled topology authoring."""
from dataclasses import dataclass
from hashlib import sha256
from time import monotonic

from pydantic import BaseModel, ConfigDict
from app.connectors.source_reference import SavedHttpConnectorReference, load_current_http_source_snapshot
from app.http.bounded_probe import ApprovedProbeRoute
from app.http.shared_request_builder import merge_saved_http_source_config
from app.native_mcp.configuration_review import _canonical, read_only_review
from app.native_mcp.discovery_analysis import RecordSelection, _bounded_payload, _member
from app.native_mcp.discovery_session import BoundDiscoverySample, EventCheckpointChoice, confirm_event_checkpoint
from app.native_mcp.topology_plan import TopologyRejected
from app.pollers.http_poller import HttpPoller
from app.runtime.numeric_cursor import numeric_cursor, SEMANTICS
from app.runtime.dataplane import extract_events


class CursorProbeDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    reference: SavedHttpConnectorReference
    selection: RecordSelection
    choice: EventCheckpointChoice


@dataclass(frozen=True, repr=False)
class CursorObservation:
    context_digest: str
    route_digest: str
    record_count: int
    suffix_count: int
    _expires_at: float
    vendor_request_tested: bool = True
    persisted: bool = False
    checkpoint_advanced: bool = False


def _digest(value):
    return sha256(_canonical(value)).hexdigest()


def cursor_config(choice):
    if choice.strategy != "cursor":
        raise TopologyRejected("VENDOR_CURSOR_PROFILE_UNSUPPORTED")
    return {"incremental_fetch":{"strategy":"cursor","cursor_field":choice.field_path,
                                "cursor_semantics":SEMANTICS},
            "pagination":{"type":"Cursor based","cursor_param":choice.request_parameter},
            "params":{choice.request_parameter:"{{checkpoint.next_cursor}}"}}


def capture_cursor_context(db, draft, sample):
    if (type(draft) is not CursorProbeDraft or type(sample) is not BoundDiscoverySample
            or sample._draft.reference != draft.reference):
        raise TopologyRejected("VENDOR_CURSOR_SAMPLE_REQUIRED")
    try:
        selected=sample.select(db,draft.selection)
        if selected.sample_capped or not selected.sample_target_met or not selected.field_counts_complete:
            raise TopologyRejected("VENDOR_CURSOR_COMPLETE_SAMPLE_REQUIRED")
        confirm_event_checkpoint(db,sample,draft.selection,draft.choice)
        cfg={"method":"GET","endpoint":sample._draft.endpoint,
             "event_array_path":draft.selection.event_array_path,
             "event_root_path":"" if draft.selection.event_root_path=="$" else draft.selection.event_root_path,
             **cursor_config(draft.choice)}
        spec=numeric_cursor(cfg)
        payload=_bounded_payload(sample._result)
        raw=_member(payload,draft.selection.event_array_path)
        events=[_member(event,draft.selection.event_root_path) for event in raw]
        if extract_events(payload,cfg["event_array_path"],cfg["event_root_path"] or None)!=events:
            raise TopologyRejected("VENDOR_CURSOR_RECORD_SELECTION_MISMATCH")
        values=spec.values(events,after=0)
        snapshot=load_current_http_source_snapshot(db,draft.reference)
        source=merge_saved_http_source_config(snapshot.config_json,snapshot.auth_json)
        context=_digest({"draft":draft,"source":snapshot,"sample":payload,"expires":sample._expires_at})
        return context,source,cfg,payload,events,values
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("VENDOR_CURSOR_PROFILE_UNSUPPORTED") from None


def probe_vendor_cursor(factory,draft,sample,route,*,expected_context):
    if type(route) is not ApprovedProbeRoute:
        raise TopologyRejected("APPROVED_PROBE_ROUTE_REQUIRED")
    context,source,cfg,payload,events,values=read_only_review(factory,
        lambda db:capture_cursor_context(db,draft,sample))
    if context!=expected_context:
        raise TopologyRejected("VENDOR_CURSOR_CONTEXT_CHANGED")
    spec=numeric_cursor(cfg)
    boundary=values[len(values)//2-1]
    try:
        # Each request has a separately exact numeric query restriction
        # derived from the reviewed sample, no unbounded vendor paging.
        first=HttpPoller(approved_probe_route=route,approved_numeric_query=(spec.parameter,0)).fetch(
            source,cfg,{"next_cursor":0})
        if _digest(first)!=_digest(payload):
            raise TopologyRejected("VENDOR_CURSOR_INITIAL_RESPONSE_MISMATCH")
        second=HttpPoller(approved_probe_route=route,approved_numeric_query=(spec.parameter,boundary)).fetch(
            source,cfg,{"next_cursor":boundary})
        suffix=extract_events(second,cfg["event_array_path"],cfg["event_root_path"] or None)
        explicit=[_member(event,draft.selection.event_root_path) for event in _member(second,cfg["event_array_path"])]
        if suffix!=explicit or suffix!=[e for e,v in zip(events,values) if v>boundary]:
            raise TopologyRejected("VENDOR_CURSOR_SUFFIX_MISMATCH")
        spec.values(suffix,after=boundary)
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("VENDOR_CURSOR_REQUEST_UNCONFIRMED") from None
    current,*_=read_only_review(factory,lambda db:capture_cursor_context(db,draft,sample))
    if current!=context:
        raise TopologyRejected("VENDOR_CURSOR_CONTEXT_CHANGED")
    return CursorObservation(context,_digest(route),len(events),len(suffix),sample._expires_at)


def verified_cursor_config(db,sample,selection,choice):
    proof=sample._cursor_proof
    if type(proof) is not CursorObservation or monotonic()>=proof._expires_at:
        raise TopologyRejected("VENDOR_INCREMENTAL_TEST_REQUIRED")
    draft=CursorProbeDraft(reference=sample._draft.reference,selection=selection,choice=choice)
    context,*_=capture_cursor_context(db,draft,sample)
    if context!=proof.context_digest:
        raise TopologyRejected("VENDOR_CURSOR_CONTEXT_CHANGED")
    return cursor_config(choice)
