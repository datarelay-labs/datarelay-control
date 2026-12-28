"""Keep event data out of configuration exports (BFS F-2776).

An export file leaves the site. Secrets are masked by the export builder; this module leaves out
what a delivered event contained: the field samples of the union schema and the last event of a
checkpoint. The resume position is configuration state and stays.
"""

from __future__ import annotations

from typing import Any

from app.http.shared_request_builder import build_runtime_checkpoint_template_context
from app.runtime.incremental_fetch import parse_incremental_fetch_config

_SAMPLE_LIST_KEYS = frozenset({"sample_values", "extracted_events"})
_SAMPLE_KEYS = frozenset({"sample_event", "sample_payload"})
_LAST_EVENT_KEY = "last_success_event"
_DELIVERY_CHECKPOINT_KEY = "delivery_checkpoint"

# Where Control itself notes the position of file, object and database sources in the event.
_POSITION_KEYS = (
    "s3_key",
    "s3_last_modified",
    "s3_etag",
    "remote_path",
    "remote_mtime",
    "remote_size",
    "gdc_remote_path",
    "gdc_remote_mtime",
    "gdc_remote_size",
    "gdc_remote_offset",
    "gdc_remote_hash",
    "gdc_db_watermark",
    "gdc_db_order_value",
)


def without_event_samples(value: Any) -> Any:
    """Copy of a configuration document without sample values of received events."""

    if isinstance(value, dict):
        return {
            key: [] if key in _SAMPLE_LIST_KEYS else without_event_samples(item)
            for key, item in value.items()
            if key not in _SAMPLE_KEYS
        }
    if isinstance(value, list):
        return [without_event_samples(item) for item in value]
    return value


def checkpoint_without_event(checkpoint: Any, stream_config: dict[str, Any] | None) -> dict[str, Any]:
    """Checkpoint that resumes at the same position but does not carry the last delivered event.

    A position that is only stored inside the event is copied next to it first, the same way the
    runtime reads it, so an import continues where the exported Stream stopped.
    """

    out = dict(checkpoint) if isinstance(checkpoint, dict) else {}
    config = stream_config if isinstance(stream_config, dict) else {}
    event = out.get(_LAST_EVENT_KEY)
    if isinstance(event, dict):
        if not parse_incremental_fetch_config(config).framework_enabled:
            out = build_runtime_checkpoint_template_context(out, config)
        columns = (config.get("checkpoint_column"), config.get("checkpoint_order_column"))
        keep = (*_POSITION_KEYS, *(str(column).strip() for column in columns if column))
        position = {key: event[key] for key in keep if event.get(key) is not None}
        out.pop(_LAST_EVENT_KEY)
        if position:
            out[_LAST_EVENT_KEY] = position
    if isinstance(out.get(_DELIVERY_CHECKPOINT_KEY), dict):
        out[_DELIVERY_CHECKPOINT_KEY] = checkpoint_without_event(out[_DELIVERY_CHECKPOINT_KEY], config)
    return out
