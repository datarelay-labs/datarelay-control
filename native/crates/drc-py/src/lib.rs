//! `datarelay_dataplane._native` — the Rust data plane exposed to Python.
//!
//! Python remains the control plane (API, UI, RBAC, governance, configuration
//! and persistence). Everything that touches event payloads at runtime is
//! executed here, one batch per boundary crossing.

mod convert;
mod errors;
mod formatters;
mod payload;
mod plane_api;
mod pyjson;
mod pytext;
mod schema;
mod protect_api;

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
    m.add_function(wrap_pyfunction!(protect_api::collect_tokenization_targets, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::parse_protection_path, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::full_mask_value, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::partial_mask_value, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::hash_mask_value, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::leaf_segment, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::evaluate_pattern_rules, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::pem_pattern_match, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::email_pattern_match, m)?)?;
    m.add_function(wrap_pyfunction!(protect_api::match_ai_policy_conditions, m)?)?;
    m.add_class::<protect_api::PySensitiveDetector>()?;
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    Ok(())
}
