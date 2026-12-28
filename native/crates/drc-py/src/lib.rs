//! `datarelay_dataplane._native` — the Rust data plane exposed to Python.
//!
//! Python remains the control plane (API, UI, RBAC, governance, configuration
//! and persistence). Everything that touches event payloads at runtime is
//! executed here, one batch per boundary crossing.

mod convert;
mod enrich_api;
mod errors;
mod formatters;
mod payload;
mod plane_api;
mod protect_api;
mod pyjson;
mod pytext;
mod regex_api;
mod schema;

use pyo3::prelude::*;

#[pymodule]
fn _native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(errors::configure_errors, m)?)?;
    m.add_function(wrap_pyfunction!(plane_api::extract_events, m)?)?;
    m.add_function(wrap_pyfunction!(plane_api::find_values, m)?)?;
    m.add_function(wrap_pyfunction!(plane_api::find_with_paths, m)?)?;
    m.add_function(wrap_pyfunction!(plane_api::extract_one, m)?)?;
    m.add_function(wrap_pyfunction!(plane_api::extract_all, m)?)?;
    m.add_class::<plane_api::PyBasicMapping>()?;
    m.add_function(wrap_pyfunction!(
        plane_api::build_residual_after_mapping,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        plane_api::merge_unknown_field_pass_through,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(plane_api::copy_json_value, m)?)?;
    m.add_function(wrap_pyfunction!(pyjson::json_dumps, m)?)?;
    m.add_function(wrap_pyfunction!(pyjson::json_dumps_bytes, m)?)?;
    m.add_function(wrap_pyfunction!(pyjson::json_loads, m)?)?;
    m.add_function(wrap_pyfunction!(pyjson::json_loads_many, m)?)?;
    m.add_function(wrap_pyfunction!(formatters::compact_event_json, m)?)?;
    m.add_function(wrap_pyfunction!(formatters::format_delivery_lines, m)?)?;
    m.add_function(wrap_pyfunction!(formatters::resolve_message_prefix, m)?)?;
    m.add_function(wrap_pyfunction!(formatters::webhook_prefixed_body, m)?)?;
    m.add_function(wrap_pyfunction!(formatters::rfc5424_messages, m)?)?;
    m.add_function(wrap_pyfunction!(payload::event_fingerprints, m)?)?;
    m.add_function(wrap_pyfunction!(payload::checkpoint_anchor, m)?)?;
    m.add_function(wrap_pyfunction!(payload::stamp_classification_level, m)?)?;
    m.add_function(wrap_pyfunction!(payload::classification_level_values, m)?)?;
    m.add_function(wrap_pyfunction!(payload::extract_dedup_keys, m)?)?;
    m.add_function(wrap_pyfunction!(payload::copy_transport_metadata, m)?)?;
    m.add_function(wrap_pyfunction!(payload::shallow_copy_events, m)?)?;
    m.add_function(wrap_pyfunction!(schema::collect_event_field_paths, m)?)?;
    m.add_function(wrap_pyfunction!(schema::collect_field_paths, m)?)?;
    m.add_function(wrap_pyfunction!(schema::field_occurrences, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::protect_events, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::trace_fields, m)?)?;
    m.add_function(wrap_pyfunction!(
        protect_api::collect_tokenization_targets,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(protect_api::parse_protection_path, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::full_mask_value, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::partial_mask_value, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::hash_mask_value, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::leaf_segment, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::evaluate_pattern_rules, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::pem_pattern_match, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::email_pattern_match, m)?)?;
    m.add_function(wrap_pyfunction!(
        protect_api::match_ai_policy_conditions,
        m
    )?)?;
    m.add_class::<protect_api::PySensitiveDetector>()?;
    m.add_function(wrap_pyfunction!(
        enrich_api::evaluate_field_transform_rule,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        enrich_api::apply_field_transform_rules,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(enrich_api::apply_full_event_mapping, m)?)?;
    m.add_function(wrap_pyfunction!(
        enrich_api::apply_full_event_regex_mapping,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        enrich_api::apply_full_event_jsonata_mapping,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(enrich_api::map_event_with_transforms, m)?)?;
    m.add_function(wrap_pyfunction!(enrich_api::map_batch_with_results, m)?)?;
    m.add_function(wrap_pyfunction!(
        enrich_api::map_batch_full_with_results,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(enrich_api::map_batch_full_strict, m)?)?;
    m.add_function(wrap_pyfunction!(enrich_api::map_batch_transform_strict, m)?)?;
    m.add_function(wrap_pyfunction!(enrich_api::enrich_event, m)?)?;
    m.add_function(wrap_pyfunction!(enrich_api::enrich_batch, m)?)?;
    m.add_function(wrap_pyfunction!(enrich_api::enrich_trace, m)?)?;
    m.add_function(wrap_pyfunction!(
        enrich_api::evaluate_calculated_expression,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        enrich_api::evaluate_operator_expression,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(
        enrich_api::evaluate_condition_expression,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(enrich_api::expression_syntax_error, m)?)?;
    m.add_function(wrap_pyfunction!(
        enrich_api::expression_field_references,
        m
    )?)?;
    m.add_function(wrap_pyfunction!(enrich_api::validate_regex, m)?)?;
    m.add_function(wrap_pyfunction!(regex_api::regex_search, m)?)?;
    m.add_function(wrap_pyfunction!(enrich_api::validate_jsonata, m)?)?;
    m.add_function(wrap_pyfunction!(enrich_api::sanitize_delivery_event, m)?)?;
    m.add_function(wrap_pyfunction!(enrich_api::get_field_value, m)?)?;
    m.add_function(wrap_pyfunction!(enrich_api::has_field_value, m)?)?;
    m.add_function(wrap_pyfunction!(enrich_api::is_valid_field_path, m)?)?;
    m.add_function(wrap_pyfunction!(enrich_api::lookup_value, m)?)?;
    m.add_function(wrap_pyfunction!(enrich_api::lookup_table_exists, m)?)?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    Ok(())
}
