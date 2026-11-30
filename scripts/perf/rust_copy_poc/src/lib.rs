//! Experimental JSON-container copy kernel; not part of the installed runtime.
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};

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

// The trie is keyed by Python strings/integers, avoiding UTF-8 conversion
// (including lone surrogates). None is the terminal marker.
fn residual_value<'py>(
    value: &Bound<'py, PyAny>,
    trie: &Bound<'py, PyDict>,
    depth: usize,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    if depth >= MAX_DEPTH {
        return Ok(None);
    }
    if trie.is_empty() {
        return copy_value(value, depth);
    }
    let py = value.py();
    if value.is_exact_instance_of::<PyDict>() {
        let out = PyDict::new(py);
        for (key, item) in value.cast::<PyDict>()?.iter() {
            if !key.is_exact_instance_of::<PyString>() {
                return Ok(None);
            }
            if let Some(branch) = trie.get_item(&key)? {
                let branch = branch.cast::<PyDict>()?;
                if branch.contains(py.None())? {
                    // Validate even consumed values to preserve fallback behavior.
                    if copy_value(&item, depth + 1)?.is_none() {
                        return Ok(None);
                    }
                    continue;
                }
                let Some(copied) = residual_value(&item, branch, depth + 1)? else {
                    return Ok(None);
                };
                if !empty_container(&copied)? {
                    out.set_item(key, copied)?;
                }
            } else {
                let Some(copied) = copy_value(&item, depth + 1)? else {
                    return Ok(None);
                };
                out.set_item(key, copied)?;
            }
        }
        Ok(Some(out.into_any()))
    } else if value.is_exact_instance_of::<PyList>() {
        let out = PyList::empty(py);
        for (index, item) in value.cast::<PyList>()?.iter().enumerate() {
            if let Some(branch) = trie.get_item(index)? {
                let branch = branch.cast::<PyDict>()?;
                if branch.contains(py.None())? {
                    if copy_value(&item, depth + 1)?.is_none() {
                        return Ok(None);
                    }
                    continue;
                }
                let Some(copied) = residual_value(&item, branch, depth + 1)? else {
                    return Ok(None);
                };
                if !empty_container(&copied)? {
                    out.append(copied)?;
                }
            } else {
                let Some(copied) = copy_value(&item, depth + 1)? else {
                    return Ok(None);
                };
                out.append(copied)?;
            }
        }
        Ok(Some(out.into_any()))
    } else {
        Ok(None)
    }
}

fn empty_container(value: &Bound<'_, PyAny>) -> PyResult<bool> {
    if value.is_exact_instance_of::<PyDict>() {
        return Ok(value.cast::<PyDict>()?.is_empty());
    }
    if value.is_exact_instance_of::<PyList>() {
        return Ok(value.cast::<PyList>()?.is_empty());
    }
    Ok(false)
}

#[pyfunction]
fn try_residual<'py>(
    event: &Bound<'py, PyAny>,
    paths: &Bound<'py, PyTuple>,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    if !event.is_exact_instance_of::<PyDict>() {
        return Ok(None);
    }
    let py = event.py();
    let trie = PyDict::new(py);
    for path in paths.iter() {
        if !path.is_exact_instance_of::<PyTuple>() {
            return Ok(None);
        }
        let path = path.cast::<PyTuple>()?;
        if path.len() >= MAX_DEPTH {
            return Ok(None);
        }
        let mut node = trie.clone();
        let mut source = event.clone();
        for part in path.iter() {
            // Validate against the original source before projection.
            if part.is_exact_instance_of::<PyString>() && source.is_exact_instance_of::<PyDict>() {
                let Some(next) = source.cast::<PyDict>()?.get_item(&part)? else {
                    return Ok(None);
                };
                source = next;
            } else if part.is_exact_instance_of::<PyInt>()
                && source.is_exact_instance_of::<PyList>()
            {
                let Ok(index) = part.extract::<usize>() else {
                    return Ok(None);
                };
                let list = source.cast::<PyList>()?;
                if index >= list.len() {
                    return Ok(None);
                }
                source = list.get_item(index)?;
            } else {
                return Ok(None);
            }
            node = if let Some(existing) = node.get_item(&part)? {
                existing.cast_into::<PyDict>()?
            } else {
                let branch = PyDict::new(py);
                node.set_item(part, &branch)?;
                branch
            };
        }
        node.set_item(py.None(), true)?;
    }
    if trie.contains(py.None())? {
        if copy_value(event, 0)?.is_none() {
            return Ok(None);
        }
        return Ok(Some(PyDict::new(py).into_any()));
    }
    residual_value(event, &trie, 0)
}

#[pymodule]
fn control_copy_poc(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(try_copy_json, module)?)?;
    module.add_function(wrap_pyfunction!(try_residual, module)?)?;
    Ok(())
}
