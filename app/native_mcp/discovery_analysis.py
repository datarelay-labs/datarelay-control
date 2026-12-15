"""Bounded, unmounted analysis of a trusted product API-test result.

Field names and paths are still customer data. This is an internal projection,
not an authorization decision, transport limit, or public MCP response.
"""
from __future__ import annotations

import json
import math
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.runtime.dataplane import extract_events
from app.runtime.response_analysis import detect_event_array_candidates, detect_checkpoint_candidates
from app.runtime.schemas import HttpApiTestResponse
from app.schema_observation.path_walker import collect_paths_from_events
from app.schema_observation.occurrence_tracking import collect_occurrence_batch

MAX_SAMPLE_BYTES = 128 * 1024
MAX_NODES = 4000
MAX_DEPTH = 12
MAX_RECORDS = 20
MAX_FIELDS = 256
MAX_CANDIDATES = 24
MAX_OUTPUT_BYTES = 64 * 1024

# First slice: explicit object members only. No wildcard, expression or index.
_PATH = re.compile(r"\$(?:\.[A-Za-z_][A-Za-z0-9_]{0,63}){0,12}\Z")


class DiscoveryAnalysisRejected(ValueError):
    def __init__(self):
        super().__init__("DISCOVERY_SAMPLE_UNAVAILABLE_OR_UNSUPPORTED")


def _valid_path(path: object) -> bool:
    return type(path) is str and len(path) <= 256 and bool(_PATH.fullmatch(path))


def _bounded_payload(result: HttpApiTestResponse):
    if (type(result) is not HttpApiTestResponse or result.ok is not True
            or result.response is None or result.analysis is None
            or result.analysis.preview_error is not None
            or result.analysis.response_summary.truncation is not None
            or not 200 <= result.response.status_code < 300):
        raise DiscoveryAnalysisRejected()
    root = result.response.parsed_json
    if type(root) not in (dict, list):
        raise DiscoveryAnalysisRejected()
    if result.analysis.response_summary.approx_size_bytes > MAX_SAMPLE_BYTES:
        raise DiscoveryAnalysisRejected()
    # Bound the parsed structure before calling legacy recursive analysis.
    # This is not a replacement for a byte limit enforced on HTTP transport.
    stack = [(root, 0)]
    visited = text_bytes = 0
    while stack:
        value, depth = stack.pop()
        visited += 1
        if visited > MAX_NODES or depth > MAX_DEPTH:
            raise DiscoveryAnalysisRejected()
        if type(value) is dict:
            if len(value) > MAX_NODES - visited - len(stack):
                raise DiscoveryAnalysisRejected()
            for key, child in value.items():
                if type(key) is not str or len(key) > 256:
                    raise DiscoveryAnalysisRejected()
                text_bytes += len(key.encode("utf-8", errors="replace"))
                stack.append((child, depth + 1))
        elif type(value) is list:
            if len(value) > MAX_NODES - visited - len(stack):
                raise DiscoveryAnalysisRejected()
            stack.extend((child, depth + 1) for child in value)
        elif type(value) is str:
            if len(value) > MAX_SAMPLE_BYTES:
                raise DiscoveryAnalysisRejected()
            text_bytes += len(value.encode("utf-8", errors="replace"))
        elif type(value) is int:
            if value.bit_length() > 128:
                raise DiscoveryAnalysisRejected()
        elif type(value) is float:
            if not math.isfinite(value):
                raise DiscoveryAnalysisRejected()
        elif value is not None and type(value) is not bool:
            raise DiscoveryAnalysisRejected()
        if text_bytes > MAX_SAMPLE_BYTES:
            raise DiscoveryAnalysisRejected()
    try:
        size = len(json.dumps(root, ensure_ascii=True, allow_nan=False,
                              separators=(",", ":")).encode("ascii"))
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise DiscoveryAnalysisRejected() from None
    if size > MAX_SAMPLE_BYTES:
        raise DiscoveryAnalysisRejected()
    return root


def _member(root, path):
    if not _valid_path(path):
        raise DiscoveryAnalysisRejected()
    value = root
    parts = path.split(".")[1:]
    for index, part in enumerate(parts):
        if type(value) is not dict or part not in value:
            raise DiscoveryAnalysisRejected()
        # Existing heuristic paths are dot-delimited, not escaped JSONPath.
        # A literal dotted key matching any remaining prefix is ambiguous.
        if any(".".join(parts[index:end]) in value
               for end in range(index + 2, len(parts) + 1)):
            raise DiscoveryAnalysisRejected()
        value = value[part]
    return value


class ArrayCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    path: str
    count: int
    confidence: float


class CheckpointCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    field_path: str
    scope: Literal["response", "event"]
    checkpoint_type: Literal["TIMESTAMP", "EVENT_ID", "CURSOR", "OFFSET"]
    confidence: float


class DiscoveryCandidates(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    record_paths: list[ArrayCandidate]
    pagination_candidates: list[CheckpointCandidate]
    selection_required: Literal[True] = True
    truncated: bool
    persisted: Literal[False] = False


class RecordSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    event_array_path: Annotated[str, Field(strict=True, min_length=1, max_length=256)]
    event_root_path: Annotated[str, Field(strict=True, min_length=1, max_length=256)]


class SchemaField(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    field_path: str
    field_type: Literal["null", "boolean", "integer", "number", "string", "object", "array", "mixed"]
    occurrence_count: int
    rare: bool | None


class SelectedSample(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    selection: RecordSelection
    available_records: int
    total_events: int
    sample_target_met: bool
    sample_capped: bool
    field_counts_complete: bool
    field_count_warnings: list[str]
    fields: list[SchemaField]
    checkpoint_candidates: list[CheckpointCandidate]
    persisted: Literal[False] = False
    checkpoint_advanced: Literal[False] = False
    delivery_performed: Literal[False] = False


def _checked_output(value):
    if len(value.model_dump_json().encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise DiscoveryAnalysisRejected()
    return value


def _candidate_arrays(root):
    candidates = []
    omitted = False
    for candidate in detect_event_array_candidates(root):
        try:
            records = _member(root, candidate["path"])
        except DiscoveryAnalysisRejected:
            omitted = True
            continue
        if (type(records) is not list or not records or
                any(type(record) is not dict for record in records)
                or candidate["count"] != len(records)):
            omitted = True
            continue
        candidates.append(ArrayCandidate(path=candidate["path"], count=len(records),
                                         confidence=candidate["confidence"]))
    return candidates[:MAX_CANDIDATES], omitted or len(candidates) > MAX_CANDIDATES


def _checkpoint_candidates(root, sample_events, *, pagination_only=False):
    # The existing detector merges envelope and event paths; run separately
    # to avoid conflating an envelope cursor with a per-event field.
    found = {}
    groups = [("response", root, detect_checkpoint_candidates(root, None))]
    if not pagination_only:
        groups.extend(("event", event, detect_checkpoint_candidates({}, event))
                      for event in sample_events)
    for scope, container, candidates in groups:
        for candidate in candidates:
            kind, path = candidate["checkpoint_type"], candidate["field_path"]
            if not _valid_path(path) or (pagination_only and kind not in {"CURSOR", "OFFSET"}):
                continue
            try:
                value = _member(container, path)
            except DiscoveryAnalysisRejected:
                continue
            # Confirm the actual candidate in its own envelope/event, not
            # another sampled record that happened to contain the same path.
            if type(value) not in (str, int, float) or type(value) is not type(candidate["sample_value"]):
                continue
            if value != candidate["sample_value"]:
                continue
            key = (scope, kind, path)
            item = CheckpointCandidate(field_path=path, scope=scope, checkpoint_type=kind,
                                       confidence=candidate["confidence"])
            if key not in found or item.confidence > found[key].confidence:
                found[key] = item
    ordered = sorted(found.values(), key=lambda x: (-x.confidence, x.scope, x.field_path, x.checkpoint_type))
    return ordered[:MAX_CANDIDATES]


def discover_candidates(result: HttpApiTestResponse) -> DiscoveryCandidates:
    root = _bounded_payload(result)
    arrays, omitted = _candidate_arrays(root)
    return _checked_output(DiscoveryCandidates(
        record_paths=arrays, pagination_candidates=_checkpoint_candidates(root, [], pagination_only=True),
        truncated=omitted))


def analyze_selection(result: HttpApiTestResponse, selection: RecordSelection) -> SelectedSample:
    if type(selection) is not RecordSelection:
        raise DiscoveryAnalysisRejected()
    root = _bounded_payload(result)
    arrays, _ = _candidate_arrays(root)
    if selection.event_array_path not in {candidate.path for candidate in arrays}:
        raise DiscoveryAnalysisRejected()
    records = _member(root, selection.event_array_path)
    sample = records[:MAX_RECORDS]
    selected = [_member(record, selection.event_root_path) for record in sample]
    if any(type(event) is not dict for event in selected):
        raise DiscoveryAnalysisRejected()
    # Reuse the actual runtime extractor and compare exact result with the
    # explicit selection. No implicit fallback to a different event root.
    try:
        extracted = extract_events(sample, None, None if selection.event_root_path == "$"
                                   else selection.event_root_path)
    except Exception:
        raise DiscoveryAnalysisRejected() from None
    if extracted != selected or not extracted:
        raise DiscoveryAnalysisRejected()
    paths = collect_paths_from_events(extracted, max_depth=MAX_DEPTH,
                                     max_paths=MAX_FIELDS, max_events=MAX_RECORDS)
    evidence = collect_occurrence_batch(extracted, batch_paths=paths, max_depth=MAX_DEPTH,
                                        max_paths=MAX_FIELDS)
    fields = []
    for path, kind in sorted(paths.items()):
        if len(path) > 256 or not path.startswith("$"):
            raise DiscoveryAnalysisRejected()
        count = evidence.present_by_path.get(path, 0)
        if not 0 <= count <= len(extracted):
            raise DiscoveryAnalysisRejected()
        fields.append(SchemaField(field_path=path, field_type=kind, occurrence_count=count,
                                  rare=(count * 10 < len(extracted) * 3) if evidence.complete else None))
    return _checked_output(SelectedSample(
        selection=selection, available_records=len(records), total_events=len(extracted),
        sample_target_met=len(extracted) >= 10, sample_capped=len(records) > len(extracted),
        field_counts_complete=evidence.complete, field_count_warnings=list(evidence.warnings), fields=fields,
        checkpoint_candidates=_checkpoint_candidates(root, extracted)))
