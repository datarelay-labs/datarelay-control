"""Control-plane binding of the Rust data plane (``datarelay_dataplane``).

The Python control plane (API, UI, RBAC, governance, configuration) hands event
batches and persisted Route configuration to the native data plane and gets
processed events back. This module is the single place that wires the native
package to the control plane's exception hierarchy, so ``except ParserError`` /
``except MappingError`` handlers keep working for failures raised in Rust.
"""

from __future__ import annotations

import datarelay_dataplane as _native

from app.runtime.errors import EnrichmentError, MappingError, ParserError

_native.configure_errors(ParserError, MappingError, EnrichmentError)

BasicMapping = _native.BasicMapping
build_residual_after_mapping = _native.build_residual_after_mapping
checkpoint_anchor = _native.checkpoint_anchor
classification_level_values = _native.classification_level_values
collect_event_field_paths = _native.collect_event_field_paths
collect_field_paths = _native.collect_field_paths
compact_event_json = _native.compact_event_json
copy_json_value = _native.copy_json_value
copy_transport_metadata = _native.copy_transport_metadata
event_fingerprints = _native.event_fingerprints
extract_all = _native.extract_all
extract_dedup_keys = _native.extract_dedup_keys
extract_events = _native.extract_events
extract_one = _native.extract_one
field_occurrences = _native.field_occurrences
find_values = _native.find_values
find_with_paths = _native.find_with_paths
format_delivery_lines = _native.format_delivery_lines
json_dumps = _native.json_dumps
json_dumps_bytes = _native.json_dumps_bytes
json_loads = _native.json_loads
json_loads_many = _native.json_loads_many
merge_unknown_field_pass_through = _native.merge_unknown_field_pass_through
resolve_message_prefix = _native.resolve_message_prefix
rfc5424_messages = _native.rfc5424_messages
shallow_copy_events = _native.shallow_copy_events
stamp_classification_level = _native.stamp_classification_level
webhook_prefixed_body = _native.webhook_prefixed_body

__all__ = [
    "BasicMapping",
    "build_residual_after_mapping",
    "checkpoint_anchor",
    "classification_level_values",
    "collect_event_field_paths",
    "collect_field_paths",
    "compact_event_json",
    "copy_json_value",
    "copy_transport_metadata",
    "event_fingerprints",
    "extract_all",
    "extract_dedup_keys",
    "extract_events",
    "extract_one",
    "field_occurrences",
    "find_values",
    "find_with_paths",
    "format_delivery_lines",
    "json_dumps",
    "json_dumps_bytes",
    "json_loads",
    "json_loads_many",
    "merge_unknown_field_pass_through",
    "resolve_message_prefix",
    "rfc5424_messages",
    "shallow_copy_events",
    "stamp_classification_level",
    "webhook_prefixed_body",
]
