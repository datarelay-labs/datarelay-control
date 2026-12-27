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
SensitiveDetector = _native.SensitiveDetector
apply_field_transform_rules = _native.apply_field_transform_rules
apply_full_event_jsonata_mapping = _native.apply_full_event_jsonata_mapping
apply_full_event_mapping = _native.apply_full_event_mapping
apply_full_event_regex_mapping = _native.apply_full_event_regex_mapping
build_residual_after_mapping = _native.build_residual_after_mapping
checkpoint_anchor = _native.checkpoint_anchor
classification_level_values = _native.classification_level_values
collect_event_field_paths = _native.collect_event_field_paths
collect_field_paths = _native.collect_field_paths
collect_tokenization_targets = _native.collect_tokenization_targets
compact_event_json = _native.compact_event_json
copy_json_value = _native.copy_json_value
copy_transport_metadata = _native.copy_transport_metadata
email_pattern_match = _native.email_pattern_match
enrich_batch = _native.enrich_batch
enrich_event = _native.enrich_event
enrich_trace = _native.enrich_trace
evaluate_calculated_expression = _native.evaluate_calculated_expression
evaluate_condition_expression = _native.evaluate_condition_expression
evaluate_field_transform_rule = _native.evaluate_field_transform_rule
evaluate_operator_expression = _native.evaluate_operator_expression
evaluate_pattern_rules = _native.evaluate_pattern_rules
event_fingerprints = _native.event_fingerprints
expression_field_references = _native.expression_field_references
expression_syntax_error = _native.expression_syntax_error
extract_all = _native.extract_all
extract_dedup_keys = _native.extract_dedup_keys
extract_events = _native.extract_events
extract_one = _native.extract_one
field_occurrences = _native.field_occurrences
find_values = _native.find_values
find_with_paths = _native.find_with_paths
format_delivery_lines = _native.format_delivery_lines
full_mask_value = _native.full_mask_value
get_field_value = _native.get_field_value
has_field_value = _native.has_field_value
hash_mask_value = _native.hash_mask_value
is_valid_field_path = _native.is_valid_field_path
json_dumps = _native.json_dumps
json_dumps_bytes = _native.json_dumps_bytes
json_loads = _native.json_loads
json_loads_many = _native.json_loads_many
leaf_segment = _native.leaf_segment
lookup_table_exists = _native.lookup_table_exists
lookup_value = _native.lookup_value
map_batch_full_strict = _native.map_batch_full_strict
map_batch_full_with_results = _native.map_batch_full_with_results
map_batch_transform_strict = _native.map_batch_transform_strict
map_batch_with_results = _native.map_batch_with_results
map_event_with_transforms = _native.map_event_with_transforms
match_ai_policy_conditions = _native.match_ai_policy_conditions
merge_unknown_field_pass_through = _native.merge_unknown_field_pass_through
parse_protection_path = _native.parse_protection_path
partial_mask_value = _native.partial_mask_value
pem_pattern_match = _native.pem_pattern_match
protect_events = _native.protect_events
regex_search = _native.regex_search
resolve_message_prefix = _native.resolve_message_prefix
rfc5424_messages = _native.rfc5424_messages
sanitize_delivery_event = _native.sanitize_delivery_event
shallow_copy_events = _native.shallow_copy_events
stamp_classification_level = _native.stamp_classification_level
trace_fields = _native.trace_fields
validate_jsonata = _native.validate_jsonata
validate_regex = _native.validate_regex
webhook_prefixed_body = _native.webhook_prefixed_body

__all__ = [
    "BasicMapping",
    "SensitiveDetector",
    "apply_field_transform_rules",
    "apply_full_event_jsonata_mapping",
    "apply_full_event_mapping",
    "apply_full_event_regex_mapping",
    "build_residual_after_mapping",
    "checkpoint_anchor",
    "classification_level_values",
    "collect_event_field_paths",
    "collect_field_paths",
    "collect_tokenization_targets",
    "compact_event_json",
    "copy_json_value",
    "copy_transport_metadata",
    "email_pattern_match",
    "enrich_batch",
    "enrich_event",
    "enrich_trace",
    "evaluate_calculated_expression",
    "evaluate_condition_expression",
    "evaluate_field_transform_rule",
    "evaluate_operator_expression",
    "evaluate_pattern_rules",
    "event_fingerprints",
    "expression_field_references",
    "expression_syntax_error",
    "extract_all",
    "extract_dedup_keys",
    "extract_events",
    "extract_one",
    "field_occurrences",
    "find_values",
    "find_with_paths",
    "format_delivery_lines",
    "full_mask_value",
    "get_field_value",
    "has_field_value",
    "hash_mask_value",
    "is_valid_field_path",
    "json_dumps",
    "json_dumps_bytes",
    "json_loads",
    "json_loads_many",
    "leaf_segment",
    "lookup_table_exists",
    "lookup_value",
    "map_batch_full_strict",
    "map_batch_full_with_results",
    "map_batch_transform_strict",
    "map_batch_with_results",
    "map_event_with_transforms",
    "match_ai_policy_conditions",
    "merge_unknown_field_pass_through",
    "parse_protection_path",
    "partial_mask_value",
    "pem_pattern_match",
    "protect_events",
    "regex_search",
    "resolve_message_prefix",
    "rfc5424_messages",
    "sanitize_delivery_event",
    "shallow_copy_events",
    "stamp_classification_level",
    "trace_fields",
    "validate_jsonata",
    "validate_regex",
    "webhook_prefixed_body",
]
