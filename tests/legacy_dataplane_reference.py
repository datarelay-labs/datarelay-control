"""Reference copies of the Python data-plane helpers replaced by the Rust data plane.

Taken from commit 0cdea717 (before the move to ``app.runtime.dataplane``) and kept only as
the oracle for the differential parity tests in
``tests/test_native_format_payload_parity.py``. Nothing in ``app`` imports this module.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any

from app.formatters.message_prefix import (
    effective_message_prefix_enabled,
    effective_message_prefix_template,
)
from app.formatters.rfc5425_format import _head_ascii, _priority
from app.runtime.dataplane import extract_one

# --- app/formatters/message_prefix.py ---------------------------------------------------

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([^}]+?)\s*\}\}")


def compact_event_json(event: Any) -> str:
    return json.dumps(event, separators=(",", ":"))


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _event_field(event: dict[str, Any], field: str) -> str:
    raw = event.get(field)
    if raw is None:
        return ""
    return _safe_str(raw)


def resolve_message_prefix_template(template: str, *, event: dict[str, Any], context: Any = None) -> str:
    ctx = context or {}
    ts = str(ctx.get("timestamp_iso") or "").strip() or _utc_now_iso()

    def lookup(key: str) -> str:
        k = key.strip()
        if k == "timestamp":
            return ts
        if k == "stream.name":
            return _safe_str(ctx.get("stream_name", ""))
        if k == "stream.id":
            sid = ctx.get("stream_id")
            return _safe_str(sid) if sid is not None else ""
        if k == "destination.name":
            return _safe_str(ctx.get("destination_name", ""))
        if k == "destination.type":
            return _safe_str(ctx.get("destination_type", ""))
        if k == "route.id":
            rid = ctx.get("route_id")
            return _safe_str(rid) if rid is not None else ""
        if k.startswith("event."):
            field = k[len("event.") :].strip()
            if not field:
                return ""
            return _event_field(event, field)
        return ""

    def repl(match: re.Match[str]) -> str:
        return lookup(match.group(1))

    return _PLACEHOLDER_RE.sub(repl, template)


def _escape_syslog_prefix_controls(prefix: str) -> str:
    return "".join(
        f"\\u{ord(char):04x}" if ord(char) < 32 or ord(char) in {127, 0x85, 0x2028, 0x2029} else char
        for char in prefix
    )


def format_single_delivery_line(
    event: dict[str, Any],
    route_formatter: dict[str, Any] | None,
    destination_type: str,
    *,
    prefix_context: Any = None,
) -> str:
    rf = dict(route_formatter or {})
    payload = compact_event_json(event)
    if not effective_message_prefix_enabled(rf, destination_type):
        return payload
    template = effective_message_prefix_template(rf)
    resolved = resolve_message_prefix_template(template, event=event, context=prefix_context)
    if str(destination_type or "").upper().startswith("SYSLOG"):
        resolved = _escape_syslog_prefix_controls(resolved)
    return f"{resolved.rstrip()} {payload}"


def webhook_prefixed_body(batch: list[dict[str, Any]], prefix_template: str, prefix_context: Any) -> bytes:
    """``WebhookSender.send`` prefix-mode body."""

    text = "\n".join(
        f"{resolve_message_prefix_template(prefix_template, event=event, context=prefix_context).rstrip()} "
        f"{compact_event_json(event)}"
        for event in batch
    )
    return text.encode("utf-8")


# --- app/formatters/rfc5425_format.py ---------------------------------------------------

_UTF8_BOM = b"\xef\xbb\xbf"
_MAX_FRAME = 1024 * 1024


def _timestamp(iso: str | None) -> str:
    if iso is None:
        dt = datetime.now(timezone.utc)
    elif iso == "-":
        return "-"
    else:
        try:
            dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("RFC 5424 timestamp is not valid ISO 8601") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("RFC 5424 timestamp must specify a timezone")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def rfc5424_json(event: Any, formatter_config: dict[str, Any], *, timestamp_iso: str | None = None) -> bytes:
    if not isinstance(event, dict):
        raise ValueError("Syslog RFC event must be a JSON object")
    nested = formatter_config.get("syslog") or {}
    if not isinstance(nested, dict):
        raise ValueError("syslog formatter configuration must be a dictionary")
    options = dict(formatter_config)
    options.update(nested)
    pri = _priority(options)
    hostname = _head_ascii(options.get("hostname", "gdc"), "hostname")
    app_name = _head_ascii(options.get("app_name", "generic-connector"), "app_name")
    procid = _head_ascii(options.get("procid", "-"), "procid")
    msgid = _head_ascii(options.get("tag", "event"), "msgid")
    stamp = _timestamp(timestamp_iso)
    header = f"<{pri}>1 {stamp} {hostname} {app_name} {procid} {msgid} - ".encode("ascii")
    msg = json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    wire = header + _UTF8_BOM + msg
    if len(wire) > _MAX_FRAME:
        raise ValueError("RFC 5425 Syslog message exceeds standard-mode size limit")
    return wire


# --- app/checkpoints/route_delivery_state.py --------------------------------------------

_FINGERPRINT_HEX_LEN = 32
_INTERNAL_META_PREFIX = "__gdc_"


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def checkpoint_anchor(base_checkpoint: Any) -> str:
    return _sha256_hex(_canonical_json(base_checkpoint or None))[:_FINGERPRINT_HEX_LEN]


def event_fingerprints(events: list[Any]) -> list[str]:
    seen: dict[str, int] = {}
    out: list[str] = []
    for event in events:
        if isinstance(event, dict):
            payload: Any = {
                key: value
                for key, value in event.items()
                if not (isinstance(key, str) and key.startswith(_INTERNAL_META_PREFIX))
            }
        else:
            payload = event
        digest = _sha256_hex(_canonical_json(payload))[:_FINGERPRINT_HEX_LEN]
        occurrence = seen.get(digest, 0)
        seen[digest] = occurrence + 1
        out.append(digest if occurrence == 0 else f"{digest}#{occurrence}")
    return out


# --- app/classification/field_keys.py ---------------------------------------------------


def read_classification_level(event: dict[str, Any]) -> str | None:
    raw = event.get("classification_level_gdc")
    if raw is None:
        raw = event.get("classification_level")
    if raw is None:
        return None
    return str(raw)


def stamp_classification_level(event: dict[str, Any], level: str) -> None:
    if "classification_level" in event:
        event["classification_level_gdc"] = level
    else:
        event["classification_level"] = level


# --- app/runners/stream_dedup.py --------------------------------------------------------

GDC_DEDUP_KEY_META = "__gdc_dedup_key"
GDC_DEDUP_QUEUE_ID_META = "__gdc_dedup_queue_id"

_KEY_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "event_id": ("event_id",),
    "stellar_uuid": ("stellar_uuid", "stellarUuid"),
    "id": ("id",),
}


def _normalize_key_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (str, int, float, bool)):
        text = str(value).strip()
        return text if text else None
    return None


def extract_dedup_key(event: Any, config: Any) -> tuple[str | None, str | None]:
    if not isinstance(event, dict):
        return None, None

    key_field = config.key_field.strip()
    if key_field == "custom_jsonpath":
        path = config.custom_jsonpath
        if not path:
            return None, None
        try:
            raw = extract_one(event, path, default=None)
        except Exception:
            return None, None
        normalized = _normalize_key_value(raw)
        return (normalized, "custom_jsonpath") if normalized else (None, None)

    for alias in _KEY_FIELD_ALIASES.get(key_field, (key_field,)):
        normalized = _normalize_key_value(event.get(alias))
        if normalized:
            return normalized, key_field

    if "." in key_field or key_field.startswith("$"):
        try:
            path = key_field if key_field.startswith("$") else f"$.{key_field}"
            raw = extract_one(event, path, default=None)
            normalized = _normalize_key_value(raw)
            return (normalized, key_field) if normalized else (None, None)
        except Exception:
            return None, None

    return None, None


def dedup_ingest(events: list[Any], config: Any, seed_keys: set[str]) -> list[dict[str, Any]]:
    """Output events of the legacy ``StreamDedupQueue.ingest`` (fresh queue)."""

    import copy

    entries: list[dict[str, Any]] = []
    queue_ids: list[int] = []
    key_to_index: dict[str, int] = {}
    next_queue_id = 1

    def attach(event: dict[str, Any], dedup_key: str | None, queue_id: int) -> None:
        if dedup_key:
            event[GDC_DEDUP_KEY_META] = dedup_key
            event[GDC_DEDUP_QUEUE_ID_META] = queue_id

    def insert(event: dict[str, Any], dedup_key: str | None) -> None:
        nonlocal next_queue_id
        copied = copy.deepcopy(event)
        attach(copied, dedup_key, next_queue_id)
        entries.append(copied)
        queue_ids.append(next_queue_id)
        next_queue_id += 1
        if dedup_key:
            key_to_index[dedup_key] = len(entries) - 1

    for event in events:
        if not isinstance(event, dict):
            insert({"value": event}, None)
            continue
        dedup_key, _source = extract_dedup_key(event, config)
        if dedup_key is None:
            insert(event, None)
            continue
        in_run = dedup_key in key_to_index
        if not (in_run or dedup_key in seed_keys):
            insert(event, dedup_key)
            continue
        if config.duplicate_handling == "keep_latest" and in_run:
            idx = key_to_index[dedup_key]
            replaced = copy.deepcopy(event)
            attach(replaced, dedup_key, queue_ids[idx])
            entries[idx] = replaced
    return entries


# --- app/runners/route_stage.py ---------------------------------------------------------


def copy_transport_metadata(raw_events: list[Any], transformed: list[Any]) -> None:
    if len(raw_events) != len(transformed):
        return
    s3_meta_keys = ("s3_bucket", "s3_key", "s3_last_modified", "s3_etag", "s3_size")
    db_meta_keys = ("gdc_db_watermark", "gdc_db_order_value")
    remote_meta_keys = (
        "remote_path",
        "remote_mtime",
        "remote_size",
        "gdc_remote_path",
        "gdc_remote_mtime",
        "gdc_remote_size",
        "gdc_remote_offset",
        "gdc_remote_hash",
        "gdc_remote_protocol",
        "gdc_remote_host",
    )
    for idx, enriched in enumerate(transformed):
        raw_ev = raw_events[idx]
        if not isinstance(raw_ev, dict) or not isinstance(enriched, dict):
            continue
        for mk in s3_meta_keys + db_meta_keys + remote_meta_keys:
            if mk in raw_ev and mk not in enriched:
                enriched[mk] = raw_ev[mk]
        for key in (GDC_DEDUP_KEY_META, GDC_DEDUP_QUEUE_ID_META):
            if key in raw_ev and key not in enriched:
                enriched[key] = raw_ev[key]


# --- app/schema_observation/path_walker.py ----------------------------------------------

_PLAIN_MEMBER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _append_field_path(parent: str, key: str) -> str:
    if _PLAIN_MEMBER_RE.fullmatch(key):
        return f"{parent}.{key}"
    escapes = {"\\": r"\\", "'": r"\'", "\b": r"\b", "\f": r"\f", "\n": r"\n", "\r": r"\r", "\t": r"\t"}
    encoded = "".join(escapes.get(ch, f"\\u{ord(ch):04x}" if ord(ch) < 32 else ch) for ch in key)
    return parent + "['" + encoded + "']"


TYPE_NULL = "null"
TYPE_BOOLEAN = "boolean"
TYPE_INTEGER = "integer"
TYPE_NUMBER = "number"
TYPE_STRING = "string"
TYPE_OBJECT = "object"
TYPE_ARRAY = "array"
TYPE_MIXED = "mixed"

_ARRAY_SAMPLE_SIZE = 3


def infer_value_type(value: Any) -> str:
    if value is None:
        return TYPE_NULL
    if isinstance(value, bool):
        return TYPE_BOOLEAN
    if isinstance(value, int) and not isinstance(value, bool):
        return TYPE_INTEGER
    if isinstance(value, float):
        return TYPE_NUMBER
    if isinstance(value, str):
        return TYPE_STRING
    if isinstance(value, dict):
        return TYPE_OBJECT
    if isinstance(value, list):
        return TYPE_ARRAY
    return TYPE_STRING


def merge_inferred_types(existing: str | None, new: str) -> str:
    if not existing or existing == new:
        return new
    if existing == TYPE_MIXED or new == TYPE_MIXED:
        return TYPE_MIXED
    numeric = {TYPE_INTEGER, TYPE_NUMBER}
    if existing in numeric and new in numeric:
        return TYPE_NUMBER
    if {existing, new} <= {TYPE_NULL, existing} or {existing, new} <= {TYPE_NULL, new}:
        return new if existing == TYPE_NULL else existing
    return TYPE_MIXED


def walk_event_fields(
    value: Any,
    *,
    path: str,
    depth: int,
    max_depth: int,
    out: dict[str, str],
    max_paths: int,
) -> None:
    if len(out) >= max_paths or depth > max_depth:
        return

    value_type = infer_value_type(value)
    out[path] = merge_inferred_types(out.get(path), value_type)
    if len(out) >= max_paths:
        return

    if value_type == TYPE_OBJECT and isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                continue
            child_path = _append_field_path(path, key)
            walk_event_fields(
                child, path=child_path, depth=depth + 1, max_depth=max_depth, out=out, max_paths=max_paths
            )
            if len(out) >= max_paths:
                return
    elif value_type == TYPE_ARRAY and isinstance(value, list):
        array_path = f"{path}[]"
        out[array_path] = merge_inferred_types(out.get(array_path), TYPE_ARRAY)
        for item in value[:_ARRAY_SAMPLE_SIZE]:
            if isinstance(item, dict):
                for key, child in item.items():
                    if not isinstance(key, str):
                        continue
                    child_path = _append_field_path(array_path, key)
                    walk_event_fields(
                        child,
                        path=child_path,
                        depth=depth + 1,
                        max_depth=max_depth,
                        out=out,
                        max_paths=max_paths,
                    )
                    if len(out) >= max_paths:
                        return
            else:
                element_path = f"{array_path}[]"
                walk_event_fields(
                    item, path=element_path, depth=depth + 1, max_depth=max_depth, out=out, max_paths=max_paths
                )
                if len(out) >= max_paths:
                    return


def collect_paths_from_event(event: Any, *, max_depth: int, max_paths: int) -> dict[str, str]:
    paths: dict[str, str] = {}
    if not isinstance(event, dict):
        walk_event_fields(event, path="$", depth=0, max_depth=max_depth, out=paths, max_paths=max_paths)
        return paths

    for key, value in event.items():
        if not isinstance(key, str):
            continue
        walk_event_fields(
            value,
            path=_append_field_path("$", key),
            depth=0,
            max_depth=max_depth,
            out=paths,
            max_paths=max_paths,
        )
        if len(paths) >= max_paths:
            break
    return paths


def collect_paths_from_events(
    events: list[Any], *, max_depth: int, max_paths: int, max_events: int
) -> dict[str, str]:
    merged: dict[str, str] = {}
    for event in events[:max_events]:
        for path, typ in collect_paths_from_event(event, max_depth=max_depth, max_paths=max_paths).items():
            merged[path] = merge_inferred_types(merged.get(path), typ)
            if len(merged) >= max_paths:
                return merged
    return merged


# --- app/schema_observation/occurrence_tracking.py --------------------------------------


def _walk_sample_limit(value: Any, *, max_depth: int, max_paths: int) -> set[str]:
    warnings: set[str] = set()
    budget = [max_paths * 2 + 1]

    def walk(node: Any, depth: int) -> None:
        if budget[0] <= 0:
            warnings.add("node_inspection_limit")
            return
        budget[0] -= 1

        if depth > max_depth:
            warnings.add("depth_limit")
            return
        if isinstance(node, list):
            if len(node) > 3:
                warnings.add("array_sample_limit")
            for child in node[:3]:
                walk(child, depth + 1)
        elif isinstance(node, dict):
            for child in node.values():
                if budget[0] <= 0:
                    warnings.add("node_inspection_limit")
                    return
                walk(child, depth + 1)

    walk(value, 0)
    return warnings


def occurrence_counts(
    sample: list[Any], permitted: set[str], *, max_depth: int, max_paths: int
) -> tuple[dict[str, int], list[str]]:
    """Per-path event counts and walk warnings of the legacy ``collect_occurrence_batch``."""

    counts: dict[str, int] = {}
    warnings: set[str] = set()
    for event in sample:
        fields = collect_paths_from_event(event, max_depth=max_depth, max_paths=max_paths)
        if len(fields) >= max_paths:
            warnings.add("path_sample_limit")
        warnings.update(_walk_sample_limit(event, max_depth=max_depth, max_paths=max_paths))
        for path in permitted.intersection(fields):
            counts[path] = counts.get(path, 0) + 1
    return counts, sorted(warnings)


# --- app/runners/webhook_receiver.py ----------------------------------------------------


class InvalidNdjson(Exception):
    pass


def parse_ndjson(body: bytes) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(body.decode("utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise InvalidNdjson(f"Invalid NDJSON at line {line_no}: {exc.msg}") from exc
        if not isinstance(value, dict):
            raise InvalidNdjson(f"NDJSON line {line_no} must be a JSON object")
        events.append(value)
    return events
