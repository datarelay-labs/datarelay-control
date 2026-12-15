//! JSONPath access used by every data-plane stage.
//!
//! Compiled expressions are cached process-wide (Route configuration is reused
//! across millions of events), and the helper semantics mirror the control
//! plane's long-standing `extract_one` / `find_values` contract.

use std::collections::HashMap;
use std::sync::{Arc, Mutex, PoisonError};

use drc_core::{Value, pystr};
use drc_jsonpath::{EvalError, JsonPath, Match};

use crate::error::{PlaneError, Result};

const CACHE_LIMIT: usize = 4096;

static CACHE: Mutex<Option<HashMap<Arc<str>, JsonPath>>> = Mutex::new(None);

/// Compile (normalizing blank to `$`) with a process-wide cache.
pub fn compile(path: Option<&str>) -> Result<JsonPath> {
    let normalized = drc_jsonpath::normalize(path);
    {
        let guard = CACHE.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(found) = guard.as_ref().and_then(|c| c.get(normalized)) {
            return Ok(found.clone());
        }
    }
    let compiled = JsonPath::compile(normalized).map_err(|e| {
        PlaneError::parser(format!(
            "Invalid JSONPath expression: {} ({e})",
            pystr::repr(normalized)
        ))
    })?;
    let mut guard = CACHE.lock().unwrap_or_else(PoisonError::into_inner);
    let cache = guard.get_or_insert_with(HashMap::new);
    if cache.len() >= CACHE_LIMIT {
        cache.clear();
    }
    cache.insert(Arc::from(normalized), compiled.clone());
    Ok(compiled)
}

fn eval_error(e: &EvalError) -> PlaneError {
    PlaneError::mapping(e.to_string())
}

/// All matches (values and concrete paths) of `path` against `root`.
pub fn find_matches(expr: &JsonPath, root: &Value) -> Result<Vec<Match>> {
    expr.find(root).map_err(|e| eval_error(&e))
}

/// The first match only (`matches[0]`), or `None`.
pub fn find_first(expr: &JsonPath, root: &Value) -> Result<Option<Match>> {
    expr.find_first(root).map_err(|e| eval_error(&e))
}

/// Every value matched by `path` (any JSON root, including arrays).
pub fn find_values(root: &Value, path: Option<&str>) -> Result<Vec<Value>> {
    let expr = compile(path)?;
    expr.find_values(root).map_err(|e| eval_error(&e))
}

fn require_object(root: &Value, what: &str) -> Result<()> {
    if root.as_object().is_some() {
        Ok(())
    } else {
        Err(PlaneError::mapping(format!(
            "{what} requires root data to be a dict"
        )))
    }
}

/// First value matched by `path`, or `default` when nothing matches.
pub fn extract_one(
    root: &Value,
    path: Option<&str>,
    default: Option<Value>,
) -> Result<Option<Value>> {
    require_object(root, "extract_one")?;
    let expr = compile(path)?;
    if expr.is_root() {
        return Ok(Some(root.clone()));
    }
    Ok(expr
        .find_first(root)
        .map_err(|e| eval_error(&e))?
        .map(|m| m.value)
        .or(default))
}

/// Every value matched by `path`; the root path yields `[root]`.
pub fn extract_all(root: &Value, path: Option<&str>) -> Result<Vec<Value>> {
    require_object(root, "extract_all")?;
    let expr = compile(path)?;
    if expr.is_root() {
        return Ok(vec![root.clone()]);
    }
    expr.find_values(root).map_err(|e| eval_error(&e))
}

#[cfg(test)]
mod tests {
    use drc_core::json;

    use super::*;

    fn doc(text: &str) -> Value {
        json::parse(text).expect("valid json")
    }

    #[test]
    fn extract_one_returns_first_match_or_default() {
        let event = doc(r#"{"a": {"b": [1, 2]}, "n": null}"#);
        assert_eq!(
            extract_one(&event, Some("$.a.b[*]"), None).unwrap(),
            Some(Value::Int(1))
        );
        assert_eq!(
            extract_one(&event, Some("$.missing"), Some(Value::Int(7))).unwrap(),
            Some(Value::Int(7))
        );
        assert_eq!(extract_one(&event, Some("$.missing"), None).unwrap(), None);
        // A matched null is a match, not "missing".
        assert_eq!(
            extract_one(&event, Some("$.n"), Some(Value::Int(7))).unwrap(),
            Some(Value::Null)
        );
        assert_eq!(
            extract_one(&event, Some("  "), None).unwrap(),
            Some(event.clone())
        );
    }

    #[test]
    fn invalid_path_reports_python_style_message() {
        let err = compile(Some("a b")).unwrap_err();
        assert_eq!(err.kind, crate::ErrorKind::Parser);
        assert!(
            err.message
                .starts_with("Invalid JSONPath expression: 'a b' ("),
            "{}",
            err.message
        );
    }

    #[test]
    fn non_object_root_is_rejected() {
        let err = extract_one(&doc("[1]"), Some("$[0]"), None).unwrap_err();
        assert_eq!(err.message, "extract_one requires root data to be a dict");
    }
}
