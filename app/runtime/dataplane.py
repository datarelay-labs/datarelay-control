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

__all__ = [
    "BasicMapping",
    "build_residual_after_mapping",
    "copy_json_value",
    "extract_all",
    "extract_events",
    "extract_one",
    "find_values",
    "find_with_paths",
    "merge_unknown_field_pass_through",
]
