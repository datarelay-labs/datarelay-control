//! Conversion between Python objects and the Rust data-plane [`Value`] model.
//!
//! The boundary is crossed once per batch. Anything outside the JSON data
//! model (datetime, Decimal, bytes, tuples, subclasses of scalars, strings with
//! lone surrogates) becomes an opaque handle into a per-call side table and is
//! returned as the *same* Python object.

use std::sync::Arc;

use drc_core::{Opaque, Value, json::MAX_DEPTH, new_map};
use pyo3::exceptions::{PyRecursionError, PyTypeError};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString};

/// Owns the opaque Python objects referenced by [`Value::Opaque`] handles.
#[derive(Default)]
pub struct Boundary {
    opaque: Vec<Py<PyAny>>,
}

impl Boundary {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    fn push_opaque(&mut self, obj: &Bound<'_, PyAny>) -> PyResult<Value> {
        let type_name = obj.get_type().name()?.to_string();
        let id = u32::try_from(self.opaque.len())
            .map_err(|_| PyTypeError::new_err("too many opaque values in one batch"))?;
        self.opaque.push(obj.clone().unbind());
        Ok(Value::Opaque(Arc::new(Opaque {
            id,
            type_name: Arc::from(type_name),
        })))
    }

    /// Opaque objects referenced by [`Value::Opaque`] handles (handle id = index).
    #[must_use]
    pub fn opaque_objects(&self) -> &[Py<PyAny>] {
        &self.opaque
    }

    /// Register an object produced by the data plane and return its opaque handle.
    pub fn push_object(&mut self, obj: &Bound<'_, PyAny>) -> PyResult<Value> {
        self.push_opaque(obj)
    }

    /// Convert a Python object into a [`Value`].
    #[allow(clippy::wrong_self_convention)] // records opaque objects in the boundary table
    pub fn to_value(&mut self, obj: &Bound<'_, PyAny>) -> PyResult<Value> {
        self.convert(obj, 0)
    }

    fn convert(&mut self, obj: &Bound<'_, PyAny>, depth: usize) -> PyResult<Value> {
        if obj.is_none() {
            return Ok(Value::Null);
        }
        if obj.is_exact_instance_of::<PyBool>() {
            return Ok(Value::Bool(obj.is_truthy()?));
        }
        if obj.is_exact_instance_of::<PyInt>() {
            return match obj.extract::<i64>() {
                Ok(i) => Ok(Value::Int(i)),
                Err(_) => Ok(Value::BigInt(Arc::from(obj.str()?.to_str()?))),
            };
        }
        if obj.is_exact_instance_of::<PyFloat>() {
            return Ok(Value::Float(obj.extract::<f64>()?));
        }
        if obj.is_exact_instance_of::<PyString>() {
            let s = obj.cast::<PyString>()?;
            return match s.to_str() {
                Ok(text) => Ok(Value::Str(Arc::from(text))),
                // Lone surrogates cannot be represented in UTF-8: keep the object as-is.
                Err(_) => self.push_opaque(obj),
            };
        }
        if let Ok(dict) = obj.cast::<PyDict>() {
            if depth >= MAX_DEPTH {
                return Err(PyRecursionError::new_err(
                    "maximum recursion depth exceeded while converting a dict",
                ));
            }
            let mut map = new_map();
            for (key, value) in dict.iter() {
                let key = key.cast::<PyString>().map_err(|_| {
                    PyTypeError::new_err(format!(
                        "event keys must be strings, got {}",
                        key.get_type()
                            .name()
                            .map_or_else(|_| "object".to_owned(), |n| n.to_string())
                    ))
                })?;
                let key: Arc<str> = Arc::from(key.to_str()?);
                map.insert(key, self.convert(&value, depth + 1)?);
            }
            return Ok(Value::object(map));
        }
        if let Ok(list) = obj.cast::<PyList>() {
            if depth >= MAX_DEPTH {
                return Err(PyRecursionError::new_err(
                    "maximum recursion depth exceeded while converting a list",
                ));
            }
            let mut items = Vec::with_capacity(list.len());
            for item in list.iter() {
                items.push(self.convert(&item, depth + 1)?);
            }
            return Ok(Value::array(items));
        }
        self.push_opaque(obj)
    }

    /// The Python object behind an opaque handle.
    pub fn opaque_object<'py>(&self, py: Python<'py>, id: u32) -> PyResult<Bound<'py, PyAny>> {
        Ok(self
            .opaque
            .get(id as usize)
            .ok_or_else(|| PyTypeError::new_err("opaque handle does not belong to this call"))?
            .bind(py)
            .clone())
    }

    /// Convert a [`Value`] back into a fresh Python object tree.
    pub fn to_py<'py>(&self, py: Python<'py>, value: &Value) -> PyResult<Bound<'py, PyAny>> {
        Ok(match value {
            Value::Null => py.None().into_bound(py),
            Value::Bool(b) => PyBool::new(py, *b).to_owned().into_any(),
            Value::Int(i) => i.into_pyobject(py)?.into_any(),
            Value::BigInt(digits) => py.get_type::<PyInt>().call1((digits.as_ref(),))?,
            Value::Float(f) => PyFloat::new(py, *f).into_any(),
            Value::Str(s) => PyString::new(py, s).into_any(),
            Value::Array(items) => {
                let list = PyList::empty(py);
                for item in items.iter() {
                    list.append(self.to_py(py, item)?)?;
                }
                list.into_any()
            }
            Value::Object(map) => {
                let dict = PyDict::new(py);
                for (k, v) in map.iter() {
                    dict.set_item(PyString::new(py, k), self.to_py(py, v)?)?;
                }
                dict.into_any()
            }
            Value::Opaque(o) => self
                .opaque
                .get(o.id as usize)
                .ok_or_else(|| PyTypeError::new_err("opaque handle does not belong to this call"))?
                .bind(py)
                .clone(),
        })
    }
}
