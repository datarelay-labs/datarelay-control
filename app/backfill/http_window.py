"""Time window of a backfill on an HTTP API polling Stream (BFS F-1503).

S3, remote file and database sources select the window themselves. An HTTP API only knows the request it is
sent, so the window has to reach it through the time placeholders of the request, or be applied to the events
that come back. A Stream that offers neither cannot be backfilled by time, and the operator has to be told.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from app.http.shared_request_builder import (
    _resolve_checkpoint_value_from_event,
    build_runtime_checkpoint_template_context,
    checkpoint_timestamp_ms,
)
from app.runtime.numeric_cursor import NumericCursorRejected, numeric_cursor

SAVED_POSITION_MESSAGE = (
    "This Stream continues from a saved position (a cursor), not from a time, so a time window cannot be "
    "selected. Backfill needs a request that filters by time."
)
NO_TIME_FILTER_MESSAGE = (
    "Backfill cannot select a time window for this Stream: its request has no time placeholder and no "
    "checkpoint time field is set. In Edit Stream, add {{start_ts}} and {{end_ts}} to the request, or choose "
    "a timestamp as the checkpoint field."
)

_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_.]+)\s*\}\}")
_START_PLACEHOLDERS = frozenset({"start_ts", "start_ms", "checkpoint.gdc_backfill_start_iso"})
_END_PLACEHOLDERS = frozenset({"now", "now_ms", "end_ts", "end_ms", "gdc_backfill_end_iso"})
_TIME_KEYS = frozenset({"last_timestamp", "last_timestamp_ms"})
_POSITION_KEYS = frozenset({"cursor", "value", "last_seen", "next_cursor", "last_event_id", "last_id", "event_id"})


def _request_placeholders(stream_config: dict[str, Any]) -> set[str]:
    request = {key: value for key, value in stream_config.items() if key != "runtime_ui"}
    return set(_PLACEHOLDER.findall(json.dumps(request, default=str)))


def _request_starts_at_a_time(stream_config: dict[str, Any]) -> bool:
    used = _request_placeholders(stream_config)
    keys = {name.removeprefix("checkpoint.") for name in used if name.startswith("checkpoint.")}
    return bool(used & _START_PLACEHOLDERS) or bool(keys & (_TIME_KEYS | _POSITION_KEYS))


def _checkpoint_field_is_set(stream_config: dict[str, Any]) -> bool:
    cfg = stream_config.get("checkpoint")
    if not isinstance(cfg, dict):
        return False
    paths = cfg.get("cursor_paths")
    values = [*(paths if isinstance(paths, list) else []), *(cfg.get(key) for key in ("cursor_path", "path", "field_path"))]
    return any(str(value or "").strip() for value in values)


def http_backfill_refusal(stream_config: dict[str, Any] | None, checkpoint: dict[str, Any] | None) -> str | None:
    """Why a time window cannot be selected for this Stream, or None when it can."""

    config = dict(stream_config or {})
    try:
        if numeric_cursor(config) is not None:
            return SAVED_POSITION_MESSAGE
    except NumericCursorRejected:
        return SAVED_POSITION_MESSAGE
    saved = build_runtime_checkpoint_template_context(checkpoint, config)
    for name in _request_placeholders(config):
        key = name.removeprefix("checkpoint.")
        if name == key or key not in _TIME_KEYS | _POSITION_KEYS:
            continue
        value = saved.get(key)
        if value not in (None, "") and checkpoint_timestamp_ms(value) is None:
            return SAVED_POSITION_MESSAGE
    if _request_starts_at_a_time(config) or _checkpoint_field_is_set(config):
        return None
    return NO_TIME_FILTER_MESSAGE


def _epoch_ms(moment: datetime) -> int:
    aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)
    return int(aware.timestamp() * 1000)


def events_in_window(
    events: list[dict[str, Any]],
    *,
    stream_config: dict[str, Any],
    start: datetime,
    end: datetime,
) -> list[dict[str, Any]]:
    """Drop events outside the window: many APIs ignore a filter they do not know instead of refusing it.

    An event without a readable time is kept only when the request itself asked for the window.
    """

    low, high = _epoch_ms(start), _epoch_ms(end)
    keep_undated = _request_starts_at_a_time(stream_config)
    kept: list[dict[str, Any]] = []
    for event in events:
        value = (
            _resolve_checkpoint_value_from_event(last_event=event, stream_config=stream_config)
            if isinstance(event, dict)
            else None
        )
        at = checkpoint_timestamp_ms(value)
        if (keep_undated if at is None else low <= at <= high):
            kept.append(event)
    return kept


def event_times(events: list[dict[str, Any]], stream_config: dict[str, Any], *, source_type: str) -> list[int]:
    """Readable event times (epoch ms) in the order the API returned the events; empty for other sources."""

    times: list[int] = []
    if source_type != "HTTP_API_POLLING":
        return times
    for event in events:
        if isinstance(event, dict):
            at = checkpoint_timestamp_ms(
                _resolve_checkpoint_value_from_event(last_event=event, stream_config=stream_config)
            )
            if at is not None:
                times.append(at)
    return times


def request_can_continue(stream_config: dict[str, Any]) -> tuple[bool, bool]:
    """Whether the request can ask for a later start and for an earlier end of the window."""

    used = {name.removeprefix("checkpoint.") for name in _request_placeholders(stream_config)}
    return _request_starts_at_a_time(stream_config), bool(used & _END_PLACEHOLDERS)


def replayed_events(
    events: list[dict[str, Any]],
    *,
    source_type: str,
    stream_config: dict[str, Any],
    start: datetime,
    end: datetime,
) -> list[dict[str, Any]]:
    """What a backfill may process; only an HTTP API can answer with events outside the window."""

    if source_type != "HTTP_API_POLLING":
        return events
    return events_in_window(events, stream_config=stream_config, start=start, end=end)
