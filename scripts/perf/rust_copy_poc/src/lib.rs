//! Experimental JSON-container copy kernel; not part of the installed runtime.
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString};

const MAX_DEPTH: usize = 64;

// None denotes unsupported shape; Python must handle the original input.
// No serialization, numeric conversion, GIL release, or shared mutable output.
fn copy_value<'py>(value: &Bound<'py, PyAny>, depth: usize) -> PyResult<Option<Bound<'py, PyAny>>> {
    if depth >= MAX_DEPTH {
        return Ok(None);
    }
    let py = value.py();
    if value.is_exact_instance_of::<PyDict>() {
        let result = PyDict::new(py);
        for (key, item) in value.cast::<PyDict>()?.iter() {
            if !key.is_exact_instance_of::<PyString>() {
                return Ok(None);
            }
            let Some(copied) = copy_value(&item, depth + 1)? else {
                return Ok(None);
            };
            result.set_item(key, copied)?;
        }
        Ok(Some(result.into_any()))
    } else if value.is_exact_instance_of::<PyList>() {
        let items = value.cast::<PyList>()?;
        let result = PyList::empty(py);
        for item in items.iter() {
            let Some(copied) = copy_value(&item, depth + 1)? else {
                return Ok(None);
            };
            result.append(copied)?;
        }
        Ok(Some(result.into_any()))
    } else if value.is_none()
        || value.is_exact_instance_of::<PyString>()
        || value.is_exact_instance_of::<PyInt>()
        || value.is_exact_instance_of::<PyBool>()
        || value.is_exact_instance_of::<PyFloat>()
    {
        Ok(Some(value.clone()))
    } else {
        Ok(None)
    }
}

#[pyfunction]
fn try_copy_json<'py>(value: &Bound<'py, PyAny>) -> PyResult<Option<Bound<'py, PyAny>>> {
    copy_value(value, 0)
}

#[pymodule]
fn control_copy_poc(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(try_copy_json, module)?)?;
    Ok(())
}
