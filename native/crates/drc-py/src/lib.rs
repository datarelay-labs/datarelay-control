//! `datarelay_dataplane._native` — the Rust data plane exposed to Python.
//!
//! Python remains the control plane (API, UI, RBAC, governance, configuration
//! and persistence). Everything that touches event payloads at runtime is
//! executed here, one batch per boundary crossing.

mod convert;
mod errors;
mod plane_api;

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
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    Ok(())
}
