"""Route-level message prefix applied immediately before destination delivery."""

from __future__ import annotations

from typing import Any, TypedDict

from app.runtime.dataplane import compact_event_json as _native_compact_event_json
from app.runtime.dataplane import format_delivery_lines, resolve_message_prefix

DEFAULT_MESSAGE_PREFIX_TEMPLATE = "<134> gdc generic-connector event:"

_MESSAGE_PREFIX_KEYS = frozenset({"message_prefix_enabled", "message_prefix_template"})


class MessagePrefixResolveContext(TypedDict, total=False):
    """Metadata for template resolution at wire send time (not mutated onto events)."""

    stream_name: str
    stream_id: int
    destination_name: str
    destination_type: str
    route_id: int
    """When set, used as {{timestamp}} instead of generating a new UTC timestamp."""

    timestamp_iso: str


def compact_event_json(event: dict[str, Any]) -> str:
    """``json.dumps(event, separators=(",", ":"))`` (Rust data plane)."""

    return _native_compact_event_json(event)


def resolve_message_prefix_template(
    template: str,
    *,
    event: dict[str, Any],
    context: MessagePrefixResolveContext | None = None,
) -> str:
    """Replace supported ``{{...}}`` placeholders. Missing / unknown → empty string.

    Supported: ``timestamp`` (``context.timestamp_iso`` or the current UTC time),
    ``stream.name``, ``stream.id``, ``destination.name``, ``destination.type``,
    ``route.id`` and ``event.<field>`` (top-level event field). Rendering runs in
    the Rust data plane.
    """

    return resolve_message_prefix(template, event, context)


def build_message_prefix_context(
    *,
    stream_name: str = "",
    stream_id: int | None = None,
    destination_name: str = "",
    destination_type: str = "",
    route_id: int | None = None,
    timestamp_iso: str | None = None,
) -> MessagePrefixResolveContext:
    out: MessagePrefixResolveContext = {
        "stream_name": stream_name,
        "destination_name": destination_name,
        "destination_type": destination_type,
    }
    if stream_id is not None:
        out["stream_id"] = int(stream_id)
    if route_id is not None:
        out["route_id"] = int(route_id)
    if timestamp_iso:
        out["timestamp_iso"] = timestamp_iso
    return out


def route_formatter_without_prefix_keys(route_formatter: dict[str, Any] | None) -> dict[str, Any] | None:
    """Strip prefix keys so ``resolve_formatter_config`` can merge syslog/formatter settings."""

    if route_formatter is None:
        return None
    out = {k: v for k, v in route_formatter.items() if k not in _MESSAGE_PREFIX_KEYS}
    return out if out else None


def effective_message_prefix_enabled(route_formatter: dict[str, Any], destination_type: str) -> bool:
    """Default: enabled for SYSLOG*, disabled for WEBHOOK and unknown types."""

    if "message_prefix_enabled" in route_formatter:
        return bool(route_formatter["message_prefix_enabled"])
    dt = str(destination_type or "").strip().upper()
    if dt.startswith("SYSLOG"):
        return True
    return False


def effective_message_prefix_template(route_formatter: dict[str, Any]) -> str:
    raw = route_formatter.get("message_prefix_template")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return DEFAULT_MESSAGE_PREFIX_TEMPLATE


def _delivery_prefix_template(route_formatter: dict[str, Any], destination_type: str) -> str | None:
    if not effective_message_prefix_enabled(route_formatter, destination_type):
        return None
    return effective_message_prefix_template(route_formatter)


def _escapes_prefix_controls(destination_type: str) -> bool:
    """Syslog prefixes escape CR, LF, NUL, C0, DEL, NEL and U+2028/2029 as ``\\uXXXX``.

    This keeps source-derived prefix data from creating extra Syslog records; it only
    applies to the computed prefix, never to the JSON event.
    """

    return str(destination_type or "").upper().startswith("SYSLOG")


def format_single_delivery_line(
    event: dict[str, Any],
    route_formatter: dict[str, Any] | None,
    destination_type: str,
    *,
    prefix_context: MessagePrefixResolveContext | None = None,
) -> str:
    """One wire line: compact JSON, or resolved prefix + space + compact JSON."""

    return format_delivery_lines_syslog(
        [event],
        route_formatter,
        destination_type,
        prefix_context=prefix_context,
    )[0]


def format_delivery_lines_syslog(
    events: list[dict[str, Any]],
    route_formatter: dict[str, Any] | None,
    destination_type: str,
    *,
    prefix_context: MessagePrefixResolveContext | None = None,
) -> list[str]:
    """Wire lines for a batch (one Rust data-plane call per batch)."""

    rf = dict(route_formatter or {})
    template = _delivery_prefix_template(rf, destination_type)
    return format_delivery_lines(
        events,
        template,
        prefix_context,
        _escapes_prefix_controls(destination_type) if template is not None else False,
    )
