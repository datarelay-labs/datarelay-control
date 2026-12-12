//! Python exception mapping.
//!
//! The control plane owns its exception hierarchy (`app.runtime.errors`). It
//! registers those classes through [`configure_errors`], and the data plane
//! raises them so existing `except ParserError` / `except MappingError`
//! handlers keep working unchanged.

use std::sync::RwLock;

use drc_plane::{ErrorKind, PlaneError};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyType;

struct Registry {
    parser: Py<PyType>,
    mapping: Py<PyType>,
    enrichment: Py<PyType>,
}

static REGISTRY: RwLock<Option<Registry>> = RwLock::new(None);

/// Register the exception classes raised for parser, mapping and enrichment failures.
#[pyfunction]
pub fn configure_errors(
    parser: Bound<'_, PyType>,
    mapping: Bound<'_, PyType>,
    enrichment: Bound<'_, PyType>,
) {
    let mut guard = REGISTRY
        .write()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    *guard = Some(Registry {
        parser: parser.unbind(),
        mapping: mapping.unbind(),
        enrichment: enrichment.unbind(),
    });
}

/// Build the Python exception for a data-plane failure.
pub fn plane_err(err: PlaneError) -> PyErr {
    if err.kind == ErrorKind::Value {
        return PyValueError::new_err(err.message);
    }
    let guard = REGISTRY
        .read()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    let Some(reg) = guard.as_ref() else {
        return PyRuntimeError::new_err(format!(
            "datarelay_dataplane.configure_errors() was not called ({:?}): {}",
            err.kind, err.message
        ));
    };
    Python::attach(|py| {
        let class = match err.kind {
            ErrorKind::Parser => &reg.parser,
            ErrorKind::Mapping | ErrorKind::Value => &reg.mapping,
            ErrorKind::Enrichment => &reg.enrichment,
        };
        PyErr::from_type(class.bind(py).clone(), err.message)
    })
}
