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
copy_json_value = _native.copy_json_value
extract_all = _native.extract_all
extract_events = _native.extract_events
extract_one = _native.extract_one
find_values = _native.find_values
find_with_paths = _native.find_with_paths
merge_unknown_field_pass_through = _native.merge_unknown_field_pass_through

# Per-field transforms, full-event mapping, expressions and enrichment.
apply_field_transform_rules = _native.apply_field_transform_rules
apply_full_event_jsonata_mapping = _native.apply_full_event_jsonata_mapping
apply_full_event_mapping = _native.apply_full_event_mapping
apply_full_event_regex_mapping = _native.apply_full_event_regex_mapping
enrich_batch = _native.enrich_batch
enrich_event = _native.enrich_event
enrich_trace = _native.enrich_trace
evaluate_calculated_expression = _native.evaluate_calculated_expression
evaluate_condition_expression = _native.evaluate_condition_expression
evaluate_field_transform_rule = _native.evaluate_field_transform_rule
evaluate_operator_expression = _native.evaluate_operator_expression
expression_field_references = _native.expression_field_references
expression_syntax_error = _native.expression_syntax_error
get_field_value = _native.get_field_value
has_field_value = _native.has_field_value
is_valid_field_path = _native.is_valid_field_path
lookup_table_exists = _native.lookup_table_exists
lookup_value = _native.lookup_value
map_batch_full_strict = _native.map_batch_full_strict
map_batch_full_with_results = _native.map_batch_full_with_results
map_batch_transform_strict = _native.map_batch_transform_strict
map_batch_with_results = _native.map_batch_with_results
map_event_with_transforms = _native.map_event_with_transforms
sanitize_delivery_event = _native.sanitize_delivery_event
validate_jsonata = _native.validate_jsonata
validate_regex = _native.validate_regex

__all__ = [
    "BasicMapping",
    "apply_field_transform_rules",
    "apply_full_event_jsonata_mapping",
    "apply_full_event_mapping",
    "apply_full_event_regex_mapping",
    "build_residual_after_mapping",
    "copy_json_value",
    "enrich_batch",
    "enrich_event",
    "enrich_trace",
    "evaluate_calculated_expression",
    "evaluate_condition_expression",
    "evaluate_field_transform_rule",
    "evaluate_operator_expression",
    "expression_field_references",
    "expression_syntax_error",
    "extract_all",
    "extract_events",
    "extract_one",
    "find_values",
    "find_with_paths",
    "get_field_value",
    "has_field_value",
    "is_valid_field_path",
    "lookup_table_exists",
    "lookup_value",
    "map_batch_full_strict",
    "map_batch_full_with_results",
    "map_batch_transform_strict",
    "map_batch_with_results",
    "map_event_with_transforms",
    "merge_unknown_field_pass_through",
    "sanitize_delivery_event",
    "validate_jsonata",
    "validate_regex",
]
