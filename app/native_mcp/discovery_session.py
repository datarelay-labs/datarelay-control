"""Internal one-sample discovery workflow, never exposed as an MCP tool.

The trusted caller must establish per-call authority and egress separately.
No global cache, grant, persistent sample, network retry, or configuration
write is introduced. A sample lives only in its owning execution context.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.connectors.source_reference import (
    ConnectorReferenceRejected, require_current_http_reference, load_current_http_source_snapshot,
)
from app.http.bounded_probe import ApprovedProbeRoute
from app.http.shared_request_builder import build_shared_http_request, checkpoint_timestamp_ms, merge_saved_http_source_config
from app.http.saved_credential import require_saved_resource_auth, require_resource_headers
from app.native_mcp.connector_reference import HttpDiscoveryDraft, prepare_discovery_requests
from app.native_mcp.discovery_analysis import (
    RecordSelection, _bounded_payload, _member,
    analyze_selection, discover_candidates,
)
from app.runtime.incremental_fetch import normalize_incremental_fetch_config, parse_incremental_fetch_config
from app.runtime.preview_service import run_http_api_test
from app.runtime.schemas import HttpApiTestResponse, StreamIncrementalFetchSaveRequest

SAMPLE_TTL_SECONDS = 120


class DiscoverySessionRejected(ValueError):
    def __init__(self):
        super().__init__("DISCOVERY_SESSION_UNAVAILABLE_OR_STALE")


@dataclass(frozen=True, repr=False)
class BoundDiscoverySample:
    """Server-owned transient sample; not a client token or serializable result."""
    _draft: HttpDiscoveryDraft
    _result: HttpApiTestResponse
    _expires_at: float
    _cursor_proof: object | None = None

    def _check(self, db):
        if time.monotonic() >= self._expires_at:
            raise DiscoverySessionRejected()
        try:
            require_current_http_reference(db, self._draft.reference)
        except ConnectorReferenceRejected:
            raise DiscoverySessionRejected() from None

    def candidates(self, db):
        try:
            self._check(db)
            result = discover_candidates(self._result)
            self._check(db)
            return result
        except Exception:
            raise DiscoverySessionRejected() from None

    def select(self, db, selection: RecordSelection):
        try:
            self._check(db)
            result = analyze_selection(self._result, selection)
            self._check(db)
            return result
        except Exception:
            raise DiscoverySessionRejected() from None


def fetch_bound_sample(db, draft: HttpDiscoveryDraft, route: ApprovedProbeRoute) -> BoundDiscoverySample:
    """Execute only via the approved bounded preview path, once.

    The returned object remains internal. Before any future public dispatch,
    independent current identity, scope, egress and sample ownership must
    be established by the caller, not inferred from this object.
    """
    if type(draft) is not HttpDiscoveryDraft or type(route) is not ApprovedProbeRoute:
        raise DiscoverySessionRejected()
    try:
        _, request = prepare_discovery_requests(db, draft)
        source=load_current_http_source_snapshot(db,draft.reference)
        config=merge_saved_http_source_config(source.config_json,source.auth_json)
        auth=require_saved_resource_auth(config,exact_auth=source.auth_json)
        require_resource_headers(config.get("headers",config.get("common_headers")) or {},{},auth)
        result = run_http_api_test(request, db, expected_source_reference=draft.reference,
                                   approved_probe_route=route)
        discover_candidates(result)
        require_current_http_reference(db, draft.reference)
        return BoundDiscoverySample(draft, result, time.monotonic() + SAMPLE_TTL_SECONDS)
    except Exception:
        # Do not return product response, URL, auth details or driver errors.
        raise DiscoverySessionRejected() from None


class EventCheckpointChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    field_path: str = Field(min_length=1, max_length=256)
    strategy: Literal["cursor", "timestamp_watermark"]
    # Explicit vendor request parameter, not derived from response field name.
    request_parameter: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
    vendor_ordering_confirmed: Literal[True]


class EventCheckpointPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    strategy: Literal["cursor", "timestamp_watermark"]
    field_path: str
    request_parameter: str
    template: Literal["{{checkpoint.next_cursor}}", "{{checkpoint.last_timestamp_ms}}"]
    sample_records: int
    sample_validated: Literal[True] = True
    vendor_request_tested: Literal[False] = False
    persisted: Literal[False] = False
    checkpoint_advanced: Literal[False] = False
    executable: Literal[False] = False


def confirm_event_checkpoint(db, sample: BoundDiscoverySample,
                             selection: RecordSelection,
                             choice: EventCheckpointChoice) -> EventCheckpointPlan:
    """Validate a declared per-record checkpoint against this exact sample.

    An envelope cursor is deliberately not mapped to the current product's
    event-relative incremental strategy. This plan does not execute a
    second vendor request or claim vendor pagination compatibility.
    """
    if type(sample) is not BoundDiscoverySample or type(choice) is not EventCheckpointChoice:
        raise DiscoverySessionRejected()
    try:
        selected = sample.select(db, selection)
        expected_kinds = {"CURSOR", "EVENT_ID", "OFFSET"} if choice.strategy == "cursor" else {"TIMESTAMP"}
        if not any(item.scope == "event" and item.field_path == choice.field_path
                   and item.checkpoint_type in expected_kinds for item in selected.checkpoint_candidates):
            raise DiscoverySessionRejected()
        root = _bounded_payload(sample._result)
        records = _member(root, selection.event_array_path)
        events = [_member(record, selection.event_root_path) for record in records[:selected.total_events]]
        values = [_member(event, choice.field_path) for event in events]
        # Cursor ordering must match the current runtime's scalar comparison.
        # This first slice does not infer ordering of opaque string IDs.
        if choice.strategy == "cursor":
            if any(type(value) is not int or not 0 <= value <= 2**53 - 1 for value in values):
                raise DiscoverySessionRejected()
            if len(set(values)) != len(values):
                raise DiscoverySessionRejected()
            field_key = "cursor_field"
            template = "{{checkpoint.next_cursor}}"
            checkpoint = {"next_cursor": "42"}
        else:
            # Require uniform, explicitly zoned ISO timestamps. The existing
            # runtime compares original strings when choosing the latest event;
            # mixed offsets/precision cannot be promoted to a safe plan.
            import re
            if any(type(value) is not str or not re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value) for value in values):
                raise DiscoverySessionRejected()
            for value in values:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
                if checkpoint_timestamp_ms(value) is None:
                    raise DiscoverySessionRejected()
            if len(set(values)) != len(values):
                raise DiscoverySessionRejected()
            field_key = "watermark_field"
            template = "{{checkpoint.last_timestamp_ms}}"
            checkpoint = {"last_timestamp_ms": 1700000000000}
        product_request = StreamIncrementalFetchSaveRequest.model_validate(
            {"strategy": choice.strategy, field_key: choice.field_path})
        normalized = normalize_incremental_fetch_config(product_request.model_dump(exclude_unset=True))
        config = {
            "method": "GET", "endpoint": sample._draft.endpoint,
            "event_array_path": selection.event_array_path,
            "event_root_path": selection.event_root_path,
            "incremental_fetch": normalized,
            "pagination": {"type": "Cursor based", "cursor_param": choice.request_parameter},
            "params": {choice.request_parameter: template},
        }
        effective = parse_incremental_fetch_config(config)
        if not effective.framework_enabled or effective.strategy != choice.strategy or getattr(
                effective, field_key) != choice.field_path:
            raise DiscoverySessionRejected()
        # Verify real product request construction without actual target URL,
        # credential, checkpoint state or additional network request.
        api_plan = build_shared_http_request(source_config={"base_url": "https://fixture.invalid"},
            stream_config=config, mode="api_test", api_test_checkpoint=checkpoint)
        runtime_plan = build_shared_http_request(source_config={"base_url": "https://fixture.invalid"},
            stream_config=config, mode="runtime", checkpoint_value=checkpoint)
        expected = str(next(iter(checkpoint.values())))
        if (str(api_plan.params.get(choice.request_parameter)) != expected
                or str(runtime_plan.params.get(choice.request_parameter)) != expected):
            raise DiscoverySessionRejected()
        sample._check(db)
        return EventCheckpointPlan(strategy=choice.strategy, field_path=choice.field_path,
            request_parameter=choice.request_parameter, template=template, sample_records=len(values))
    except Exception:
        raise DiscoverySessionRejected() from None
