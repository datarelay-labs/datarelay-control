//! Schema observation walkers: field-path inventories with coarse inferred
//! types and per-event occurrence evidence, computed over a sampled batch.
//!
//! Persistence, merging with stored inventories and drift detection stay in the
//! Python control plane; this module only walks event payloads.

use std::collections::{BTreeSet, HashSet};

use indexmap::IndexMap;
use pyo3::exceptions::PyRecursionError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};

use crate::pyjson::{str_data, wtf8_to_pystr};
use crate::pytext;

const TYPE_NULL: &str = "null";
const TYPE_BOOLEAN: &str = "boolean";
const TYPE_INTEGER: &str = "integer";
const TYPE_NUMBER: &str = "number";
const TYPE_STRING: &str = "string";
const TYPE_OBJECT: &str = "object";
const TYPE_ARRAY: &str = "array";
const TYPE_MIXED: &str = "mixed";

const ARRAY_SAMPLE_SIZE: usize = 3;

type Paths = IndexMap<Vec<u8>, &'static str>;

fn infer_value_type(value: &Bound<'_, PyAny>) -> &'static str {
    if value.is_none() {
        TYPE_NULL
    } else if value.is_instance_of::<PyBool>() {
        TYPE_BOOLEAN
    } else if value.is_instance_of::<PyInt>() {
        TYPE_INTEGER
    } else if value.is_instance_of::<PyFloat>() {
        TYPE_NUMBER
    } else if value.is_instance_of::<PyString>() {
        TYPE_STRING
    } else if value.is_instance_of::<PyDict>() {
        TYPE_OBJECT
    } else if value.is_instance_of::<PyList>() {
        TYPE_ARRAY
    } else {
        TYPE_STRING
    }
}

/// `merge_inferred_types(existing, new)`.
fn merge_types(existing: Option<&'static str>, new: &'static str) -> &'static str {
    let Some(existing) = existing.filter(|e| !e.is_empty()) else {
        return new;
    };
    if existing == new {
        return new;
    }
    if existing == TYPE_MIXED || new == TYPE_MIXED {
        return TYPE_MIXED;
    }
    let numeric = |t: &str| t == TYPE_INTEGER || t == TYPE_NUMBER;
    if numeric(existing) && numeric(new) {
        return TYPE_NUMBER;
    }
    if new == TYPE_NULL {
        return existing;
    }
    if existing == TYPE_NULL {
        return new;
    }
    TYPE_MIXED
}

fn is_plain_member(key: &[u8]) -> bool {
    match key.split_first() {
        Some((first, rest)) => {
            (first.is_ascii_alphabetic() || *first == b'_')
                && rest.iter().all(|b| b.is_ascii_alphanumeric() || *b == b'_')
        }
        None => false,
    }
}

/// `_append_field_path(parent, key)`: dot for plain identifiers, else `['...']` with escapes.
fn append_field_path(parent: &[u8], key: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(parent.len() + key.len() + 4);
    out.extend_from_slice(parent);
    if is_plain_member(key) {
        out.push(b'.');
        out.extend_from_slice(key);
        return out;
    }
    out.extend_from_slice(b"['");
    for &b in key {
        match b {
            b'\\' => out.extend_from_slice(b"\\\\"),
            b'\'' => out.extend_from_slice(b"\\'"),
            0x08 => out.extend_from_slice(b"\\b"),
            0x0C => out.extend_from_slice(b"\\f"),
            b'\n' => out.extend_from_slice(b"\\n"),
            b'\r' => out.extend_from_slice(b"\\r"),
            b'\t' => out.extend_from_slice(b"\\t"),
            c if c < 0x20 => out.extend_from_slice(format!("\\u{:04x}", c).as_bytes()),
            c => out.push(c),
        }
    }
    out.extend_from_slice(b"']");
    out
}

fn dict_items<'py>(
    dict: &Bound<'py, PyAny>,
) -> PyResult<Vec<(Bound<'py, PyAny>, Bound<'py, PyAny>)>> {
    if dict.is_exact_instance_of::<PyDict>() {
        return Ok(dict.cast::<PyDict>()?.iter().collect());
    }
    dict.call_method0("items")?
        .try_iter()?
        .map(|item| {
            let item = item?;
            let pair = item.cast::<PyTuple>()?;
            Ok((pair.get_item(0)?, pair.get_item(1)?))
        })
        .collect()
}

/// `value[:3]` for a list.
fn list_head<'py>(list: &Bound<'py, PyAny>) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let list = list.cast::<PyList>()?;
    (0..list.len().min(ARRAY_SAMPLE_SIZE))
        .map(|i| list.get_item(i))
        .collect()
}

fn key_bytes(key: &Bound<'_, PyAny>) -> PyResult<Option<Vec<u8>>> {
    let Ok(text) = key.cast::<PyString>() else {
        return Ok(None);
    };
    let mut scratch = Vec::new();
    Ok(Some(str_data(text, &mut scratch)?.0.to_vec()))
}

struct Walker {
    max_depth: i64,
    max_paths: usize,
    /// Mirrors the interpreter recursion limit of the recursive Python walker.
    recursion_limit: i64,
}

impl Walker {
    fn check_recursion(&self, depth: i64) -> PyResult<()> {
        if depth >= self.recursion_limit {
            return Err(PyRecursionError::new_err(
                "maximum recursion depth exceeded",
            ));
        }
        Ok(())
    }

    /// `walk_event_fields(value, path=..., depth=..., ...)`.
    fn walk(
        &self,
        value: &Bound<'_, PyAny>,
        path: Vec<u8>,
        depth: i64,
        out: &mut Paths,
    ) -> PyResult<()> {
        if out.len() >= self.max_paths || depth > self.max_depth {
            return Ok(());
        }
        self.check_recursion(depth)?;
        let value_type = infer_value_type(value);
        let merged = merge_types(out.get(&path).copied(), value_type);
        out.insert(path.clone(), merged);
        if out.len() >= self.max_paths {
            return Ok(());
        }
        if value_type == TYPE_OBJECT {
            for (key, child) in dict_items(value)? {
                let Some(key) = key_bytes(&key)? else {
                    continue;
                };
                self.walk(&child, append_field_path(&path, &key), depth + 1, out)?;
                if out.len() >= self.max_paths {
                    return Ok(());
                }
            }
        } else if value_type == TYPE_ARRAY {
            let mut array_path = path;
            array_path.extend_from_slice(b"[]");
            let merged = merge_types(out.get(&array_path).copied(), TYPE_ARRAY);
            out.insert(array_path.clone(), merged);
            for item in list_head(value)? {
                if item.is_instance_of::<PyDict>() {
                    for (key, child) in dict_items(&item)? {
                        let Some(key) = key_bytes(&key)? else {
                            continue;
                        };
                        self.walk(&child, append_field_path(&array_path, &key), depth + 1, out)?;
                        if out.len() >= self.max_paths {
                            return Ok(());
                        }
                    }
                } else {
                    let mut element_path = array_path.clone();
                    element_path.extend_from_slice(b"[]");
                    self.walk(&item, element_path, depth + 1, out)?;
                    if out.len() >= self.max_paths {
                        return Ok(());
                    }
                }
            }
        }
        Ok(())
    }

    /// `collect_paths_from_event(event, ...)`.
    fn event_paths(&self, event: &Bound<'_, PyAny>) -> PyResult<Paths> {
        let mut paths = Paths::new();
        if !event.is_instance_of::<PyDict>() {
            self.walk(event, b"$".to_vec(), 0, &mut paths)?;
            return Ok(paths);
        }
        for (key, value) in dict_items(event)? {
            let Some(key) = key_bytes(&key)? else {
                continue;
            };
            self.walk(&value, append_field_path(b"$", &key), 0, &mut paths)?;
            if paths.len() >= self.max_paths {
                break;
            }
        }
        Ok(paths)
    }

    /// `_walk_sample_limit(value, ...)`: which sampling limits a full walk would hit.
    fn sample_limits(
        &self,
        value: &Bound<'_, PyAny>,
        warnings: &mut BTreeSet<&'static str>,
    ) -> PyResult<()> {
        let mut budget = i64::try_from(self.max_paths)
            .unwrap_or(i64::MAX)
            .saturating_mul(2)
            .saturating_add(1);
        self.limit_walk(value, 0, &mut budget, warnings)
    }

    fn limit_walk(
        &self,
        node: &Bound<'_, PyAny>,
        depth: i64,
        budget: &mut i64,
        warnings: &mut BTreeSet<&'static str>,
    ) -> PyResult<()> {
        if *budget <= 0 {
            warnings.insert("node_inspection_limit");
            return Ok(());
        }
        *budget -= 1;
        if depth > self.max_depth {
            warnings.insert("depth_limit");
            return Ok(());
        }
        self.check_recursion(depth)?;
        if node.is_instance_of::<PyList>() {
            if node.len()? > ARRAY_SAMPLE_SIZE {
                warnings.insert("array_sample_limit");
            }
            for child in list_head(node)? {
                self.limit_walk(&child, depth + 1, budget, warnings)?;
            }
        } else if node.is_instance_of::<PyDict>() {
            for (_, child) in dict_items(node)? {
                if *budget <= 0 {
                    warnings.insert("node_inspection_limit");
                    return Ok(());
                }
                self.limit_walk(&child, depth + 1, budget, warnings)?;
            }
        }
        Ok(())
    }
}

fn walker(py: Python<'_>, max_depth: i64, max_paths: i64) -> PyResult<Walker> {
    let limit: i64 = py
        .import("sys")?
        .call_method0("getrecursionlimit")?
        .extract()?;
    Ok(Walker {
        max_depth,
        max_paths: usize::try_from(max_paths.max(0)).unwrap_or(0),
        recursion_limit: limit,
    })
}

fn paths_to_dict<'py>(py: Python<'py>, paths: &Paths) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    for (path, typ) in paths {
        out.set_item(wtf8_to_pystr(py, path, pytext::has_surrogates(path))?, *typ)?;
    }
    Ok(out)
}

/// `events[:n]` with Python slice semantics.
fn head<'py>(events: &Bound<'py, PyAny>, n: i64) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let all: Vec<Bound<'py, PyAny>> = events.try_iter()?.collect::<PyResult<_>>()?;
    let len = i64::try_from(all.len()).unwrap_or(i64::MAX);
    let stop = if n < 0 { (len + n).max(0) } else { n.min(len) };
    Ok(all
        .into_iter()
        .take(usize::try_from(stop).unwrap_or(0))
        .collect())
}

/// `collect_paths_from_event(event, max_depth=..., max_paths=...)`: path -> inferred type.
#[pyfunction]
#[pyo3(signature = (event, *, max_depth, max_paths))]
pub fn collect_event_field_paths<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    max_depth: i64,
    max_paths: i64,
) -> PyResult<Bound<'py, PyDict>> {
    let walker = walker(py, max_depth, max_paths)?;
    paths_to_dict(py, &walker.event_paths(event)?)
}

/// `collect_paths_from_events(events, ...)`: merged inventory of the first `max_events` events.
#[pyfunction]
#[pyo3(signature = (events, *, max_depth, max_paths, max_events))]
pub fn collect_field_paths<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
    max_depth: i64,
    max_paths: i64,
    max_events: i64,
) -> PyResult<Bound<'py, PyDict>> {
    let walker = walker(py, max_depth, max_paths)?;
    let mut merged = Paths::new();
    'events: for event in head(events, max_events)? {
        for (path, typ) in walker.event_paths(&event)? {
            let value = merge_types(merged.get(&path).copied(), typ);
            merged.insert(path, value);
            if merged.len() >= walker.max_paths {
                break 'events;
            }
        }
    }
    paths_to_dict(py, &merged)
}

/// Per-event field occurrence evidence for `collect_occurrence_batch`.
///
/// Returns `(present_by_path, warnings)`: how many sampled events contain each
/// permitted path (at most once per event) and the sorted sampling-limit warnings
/// raised by the walk itself (`path_sample_limit`, `depth_limit`,
/// `array_sample_limit`, `node_inspection_limit`).
#[pyfunction]
#[pyo3(signature = (sample, permitted, *, max_depth, max_paths))]
pub fn field_occurrences<'py>(
    py: Python<'py>,
    sample: &Bound<'py, PyAny>,
    permitted: &Bound<'py, PyAny>,
    max_depth: i64,
    max_paths: i64,
) -> PyResult<(Bound<'py, PyDict>, Vec<&'static str>)> {
    let walker = walker(py, max_depth, max_paths)?;
    let mut allowed: HashSet<Vec<u8>> = HashSet::new();
    for path in permitted.try_iter()? {
        let path = path?;
        let mut scratch = Vec::new();
        allowed.insert(str_data(path.cast::<PyString>()?, &mut scratch)?.0.to_vec());
    }
    let mut counts: IndexMap<Vec<u8>, usize> = IndexMap::new();
    let mut warnings: BTreeSet<&'static str> = BTreeSet::new();
    for event in sample.try_iter()? {
        let event = event?;
        let fields = walker.event_paths(&event)?;
        if fields.len() >= walker.max_paths {
            warnings.insert("path_sample_limit");
        }
        walker.sample_limits(&event, &mut warnings)?;
        for path in fields.keys() {
            if allowed.contains(path) {
                *counts.entry(path.clone()).or_insert(0) += 1;
            }
        }
    }
    let out = PyDict::new(py);
    for (path, count) in &counts {
        out.set_item(
            wtf8_to_pystr(py, path, pytext::has_surrogates(path))?,
            *count,
        )?;
    }
    Ok((out, warnings.into_iter().collect()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn merge_rules_match_python() {
        assert_eq!(merge_types(None, TYPE_STRING), TYPE_STRING);
        assert_eq!(merge_types(Some(TYPE_INTEGER), TYPE_NUMBER), TYPE_NUMBER);
        assert_eq!(merge_types(Some(TYPE_NULL), TYPE_STRING), TYPE_STRING);
        assert_eq!(merge_types(Some(TYPE_STRING), TYPE_NULL), TYPE_STRING);
        assert_eq!(merge_types(Some(TYPE_STRING), TYPE_OBJECT), TYPE_MIXED);
        assert_eq!(merge_types(Some(TYPE_MIXED), TYPE_NULL), TYPE_MIXED);
    }

    #[test]
    fn field_path_quoting_matches_python() {
        assert_eq!(append_field_path(b"$", b"user_id"), b"$.user_id");
        assert_eq!(append_field_path(b"$", b"a.b"), b"$['a.b']");
        assert_eq!(
            append_field_path(b"$", b"it's\n\x01"),
            b"$['it\\'s\\n\\u0001']"
        );
        assert_eq!(append_field_path(b"$", b"9x"), b"$['9x']");
        assert_eq!(
            append_field_path(b"$", "\u{e9}".as_bytes()),
            "$['\u{e9}']".as_bytes()
        );
        assert_eq!(append_field_path(b"$", b""), b"$['']");
    }
}
