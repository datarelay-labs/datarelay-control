//! Python surface of the extraction, JSONPath and mapping stages.
//!
//! Each function crosses the boundary once for its whole input (a batch of
//! events, not one call per field).

use drc_core::{Value, json::MAX_DEPTH};
use drc_jsonpath::Seg;
use drc_plane::extract;
use drc_plane::mapping::BasicMapping;
use drc_plane::pass_through::PassThrough;
use drc_plane::paths;
use pyo3::exceptions::PyRecursionError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple};

use crate::convert::Boundary;
use crate::errors::plane_err;

fn to_py_list<'py>(
    py: Python<'py>,
    boundary: &Boundary,
    values: &[Value],
) -> PyResult<Bound<'py, PyList>> {
    let items = values
        .iter()
        .map(|v| boundary.to_py(py, v))
        .collect::<PyResult<Vec<_>>>()?;
    PyList::new(py, items)
}

/// Extract event objects from a raw response (dict, list or JSONPath selection).
#[pyfunction]
#[pyo3(signature = (raw, event_array_path=None, event_root_path=None))]
pub fn extract_events<'py>(
    py: Python<'py>,
    raw: &Bound<'py, PyAny>,
    event_array_path: Option<&str>,
    event_root_path: Option<&str>,
) -> PyResult<Bound<'py, PyList>> {
    let mut boundary = Boundary::new();
    let root = boundary.to_value(raw)?;
    let events =
        extract::extract_events(&root, event_array_path, event_root_path).map_err(plane_err)?;
    to_py_list(py, &boundary, &events)
}

/// Every value matched by `path` (any JSON root).
#[pyfunction]
#[pyo3(signature = (root, path=None))]
pub fn find_values<'py>(
    py: Python<'py>,
    root: &Bound<'py, PyAny>,
    path: Option<&str>,
) -> PyResult<Bound<'py, PyList>> {
    let mut boundary = Boundary::new();
    let value = boundary.to_value(root)?;
    let values = paths::find_values(&value, path).map_err(plane_err)?;
    to_py_list(py, &boundary, &values)
}

fn seg_to_py<'py>(py: Python<'py>, seg: &Seg) -> PyResult<Bound<'py, PyAny>> {
    Ok(match seg {
        Seg::Field(name) => PyString::new(py, name).into_any(),
        Seg::Index(i) => i.into_pyobject(py)?.into_any(),
    })
}

/// Matches as `(value, path_tuple)` pairs (diagnostics and parity tests).
#[pyfunction]
#[pyo3(signature = (root, path=None))]
pub fn find_with_paths<'py>(
    py: Python<'py>,
    root: &Bound<'py, PyAny>,
    path: Option<&str>,
) -> PyResult<Vec<(Bound<'py, PyAny>, Bound<'py, PyTuple>)>> {
    let mut boundary = Boundary::new();
    let value = boundary.to_value(root)?;
    let expr = paths::compile(path).map_err(plane_err)?;
    let matches = paths::find_matches(&expr, &value).map_err(plane_err)?;
    matches
        .iter()
        .map(|m| {
            let segs = m
                .path
                .iter()
                .map(|s| seg_to_py(py, s))
                .collect::<PyResult<Vec<_>>>()?;
            Ok((boundary.to_py(py, &m.value)?, PyTuple::new(py, segs)?))
        })
        .collect()
}

/// First value matched by `path`, or `default`.
#[pyfunction]
#[pyo3(signature = (data, path=None, default=None))]
pub fn extract_one<'py>(
    py: Python<'py>,
    data: &Bound<'py, PyAny>,
    path: Option<&str>,
    default: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let root = boundary.to_value(data)?;
    match paths::extract_one(&root, path, None).map_err(plane_err)? {
        Some(value) => boundary.to_py(py, &value),
        None => Ok(default.unwrap_or_else(|| py.None().into_bound(py))),
    }
}

/// Every value matched by `path`; the root path yields `[data]`.
#[pyfunction]
#[pyo3(signature = (data, path=None))]
pub fn extract_all<'py>(
    py: Python<'py>,
    data: &Bound<'py, PyAny>,
    path: Option<&str>,
) -> PyResult<Bound<'py, PyList>> {
    let mut boundary = Boundary::new();
    let root = boundary.to_value(data)?;
    let values = paths::extract_all(&root, path).map_err(plane_err)?;
    to_py_list(py, &boundary, &values)
}

fn compile_basic(rules: &Bound<'_, PyDict>, pass_through: bool) -> PyResult<BasicMapping> {
    let mut parsed = Vec::with_capacity(rules.len());
    for (key, value) in rules.iter() {
        parsed.push((key.extract::<String>()?, value.extract::<String>()?));
    }
    BasicMapping::compile(&parsed, pass_through).map_err(plane_err)
}

fn collect_paths(paths: &Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    paths
        .try_iter()?
        .map(|item| item?.extract::<String>())
        .collect()
}

/// A compiled basic JSONPath mapping (output field -> source path).
///
/// Compiled once from the persisted Route configuration and applied to whole
/// batches. With `pass_through` the unmapped source structure is merged into
/// each result (mapped output always wins).
#[pyclass(name = "BasicMapping", frozen, module = "datarelay_dataplane")]
pub struct PyBasicMapping {
    pub(crate) inner: BasicMapping,
}

#[pymethods]
impl PyBasicMapping {
    #[new]
    #[pyo3(signature = (rules, pass_through=false))]
    fn new(rules: &Bound<'_, PyDict>, pass_through: bool) -> PyResult<Self> {
        Ok(Self {
            inner: compile_basic(rules, pass_through)?,
        })
    }

    /// Map one event.
    fn apply<'py>(
        &self,
        py: Python<'py>,
        event: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let mut boundary = Boundary::new();
        let value = boundary.to_value(event)?;
        let mapped = self.inner.apply(&value).map_err(plane_err)?;
        boundary.to_py(py, &mapped)
    }

    /// Map a batch of events (one boundary crossing for the whole batch).
    fn apply_many<'py>(
        &self,
        py: Python<'py>,
        events: &Bound<'py, PyList>,
    ) -> PyResult<Bound<'py, PyList>> {
        let mut boundary = Boundary::new();
        let mut mapped = Vec::with_capacity(events.len());
        for event in events.iter() {
            let value = boundary.to_value(&event)?;
            mapped.push(self.inner.apply(&value).map_err(plane_err)?);
        }
        to_py_list(py, &boundary, &mapped)
    }
}

/// The event minus the structure consumed by the mapped source `paths`.
#[pyfunction]
pub fn build_residual_after_mapping<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    paths: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let pass_through = PassThrough::compile(collect_paths(paths)?.iter().map(String::as_str))
        .map_err(plane_err)?;
    let mut boundary = Boundary::new();
    let value = boundary.to_value(event)?;
    let residual = pass_through.residual(&value).map_err(plane_err)?;
    boundary.to_py(py, &residual)
}

/// Merge the unmapped remainder of `event` into `mapped` (mapped output wins).
#[pyfunction]
pub fn merge_unknown_field_pass_through<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    mapped: &Bound<'py, PyAny>,
    paths: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let pass_through = PassThrough::compile(collect_paths(paths)?.iter().map(String::as_str))
        .map_err(plane_err)?;
    let mut boundary = Boundary::new();
    let value = boundary.to_value(event)?;
    let output = boundary.to_value(mapped)?;
    let merged = pass_through.merge(&value, output).map_err(plane_err)?;
    boundary.to_py(py, &merged)
}

fn copy_node<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
    depth: usize,
) -> PyResult<Bound<'py, PyAny>> {
    if let Ok(dict) = value.cast::<PyDict>() {
        if depth >= MAX_DEPTH {
            return Err(PyRecursionError::new_err(
                "maximum recursion depth exceeded while copying a dict",
            ));
        }
        let out = PyDict::new(py);
        for (key, item) in dict.iter() {
            out.set_item(key, copy_node(py, &item, depth + 1)?)?;
        }
        return Ok(out.into_any());
    }
    if let Ok(list) = value.cast::<PyList>() {
        if depth >= MAX_DEPTH {
            return Err(PyRecursionError::new_err(
                "maximum recursion depth exceeded while copying a list",
            ));
        }
        let out = PyList::empty(py);
        for item in list.iter() {
            out.append(copy_node(py, &item, depth + 1)?)?;
        }
        return Ok(out.into_any());
    }
    Ok(value.clone())
}

/// Deep-copy nested dict/list containers; every other object is shared.
#[pyfunction]
pub fn copy_json_value<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    copy_node(py, value, 0)
}
