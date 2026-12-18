//! Event extraction: raw API response -> discrete event objects.
//!
//! Structure normalization only. Mapping and enrichment happen in later
//! stages. Events are returned as cheap copy-on-write clones, so each
//! consumer owns an isolated event without a deep copy.

use drc_core::{Value, pystr};

use crate::error::{PlaneError, Result};
use crate::paths;

fn is_set(path: Option<&str>) -> bool {
    path.is_some_and(|p| !pystr::is_blank(p))
}

fn is_tuple(value: &Value) -> bool {
    matches!(value, Value::Opaque(o) if &*o.type_name == "tuple")
}

/// Apply the optional per-event root path and require one object per event.
fn normalize_events_with_root(events: Vec<Value>, root_path: Option<&str>) -> Result<Vec<Value>> {
    if !is_set(root_path) {
        return Ok(events);
    }
    let root_path = root_path.unwrap_or_default();
    let mut out = Vec::with_capacity(events.len());
    for (idx, event) in events.iter().enumerate() {
        let mut matches = paths::find_values(event, Some(root_path))?;
        if matches.is_empty() {
            return Err(PlaneError::mapping(format!(
                "event_root_path did not match event item at index {idx}: {root_path}"
            )));
        }
        if matches.len() > 1 {
            return Err(PlaneError::mapping(format!(
                "event_root_path must resolve to exactly one value per event; \
                 event index {idx} matched {} values",
                matches.len()
            )));
        }
        let value = matches.swap_remove(0);
        if value.as_object().is_none() {
            return Err(PlaneError::mapping(format!(
                "event_root_path must resolve to an object/dict per event; \
                 event index {idx} resolved to {}",
                value.type_name()
            )));
        }
        out.push(value);
    }
    Ok(out)
}

fn dict_events_from_sequence(items: &[Value], context: &str) -> Result<Vec<Value>> {
    items
        .iter()
        .enumerate()
        .map(|(idx, item)| {
            if item.as_object().is_some() {
                Ok(item.clone())
            } else {
                Err(PlaneError::mapping(format!(
                    "{context}: expected dict at index {idx}, got {}",
                    item.type_name()
                )))
            }
        })
        .collect()
}

/// Extract the event objects of a raw response.
///
/// * Without `event_array_path` a dict is one event and a list must contain
///   only dicts.
/// * With `event_array_path` the JSONPath result is either one list of dicts,
///   one dict, or several dicts; zero matches yield no events.
///
/// An empty result is a structurally valid response without events and is
/// distinct from a [`PlaneError`], which means the response shape does not
/// match the configuration.
pub fn extract_events(
    raw: &Value,
    event_array_path: Option<&str>,
    event_root_path: Option<&str>,
) -> Result<Vec<Value>> {
    if !is_set(event_array_path) {
        return match raw {
            Value::Object(_) => normalize_events_with_root(vec![raw.clone()], event_root_path),
            Value::Array(items) => {
                let mut events = Vec::with_capacity(items.len());
                for (idx, item) in items.iter().enumerate() {
                    if item.as_object().is_none() {
                        return Err(PlaneError::mapping(format!(
                            "Expected dict items in raw list at index {idx}, got {}",
                            item.type_name()
                        )));
                    }
                    events.push(item.clone());
                }
                normalize_events_with_root(events, event_root_path)
            }
            other => Err(PlaneError::mapping(format!(
                "Without event_array_path, raw_response must be a dict or list, got {}",
                other.type_name()
            ))),
        };
    }

    if raw.is_primitive() || is_tuple(raw) {
        return Err(PlaneError::mapping(format!(
            "With event_array_path, raw_response must be a dict or list root, got {}",
            raw.type_name()
        )));
    }

    let matches = paths::find_values(raw, event_array_path)?;
    match matches.len() {
        0 => Ok(Vec::new()),
        1 => match &matches[0] {
            Value::Array(items) => normalize_events_with_root(
                dict_events_from_sequence(items, "event_array_path list result")?,
                event_root_path,
            ),
            value @ Value::Object(_) => {
                normalize_events_with_root(vec![value.clone()], event_root_path)
            }
            other => Err(PlaneError::mapping(format!(
                "event_array_path must resolve to a dict or list of dicts; got {}",
                other.type_name()
            ))),
        },
        _ => {
            let mut out = Vec::with_capacity(matches.len());
            for (i, value) in matches.into_iter().enumerate() {
                if value.as_object().is_none() {
                    return Err(PlaneError::mapping(format!(
                        "Multiple JSONPath matches must each be dict events; match {i} is {}",
                        value.type_name()
                    )));
                }
                out.push(value);
            }
            normalize_events_with_root(out, event_root_path)
        }
    }
}

#[cfg(test)]
mod tests {
    use drc_core::json;

    use super::*;

    fn doc(text: &str) -> Value {
        json::parse(text).expect("valid json")
    }

    fn msg(r: Result<Vec<Value>>) -> String {
        r.unwrap_err().message
    }

    #[test]
    fn dict_and_list_roots_without_path() {
        assert_eq!(
            extract_events(&doc(r#"{"a":1}"#), None, None)
                .unwrap()
                .len(),
            1
        );
        assert_eq!(
            extract_events(&doc(r#"[{"a":1},{"b":2}]"#), Some("  "), None)
                .unwrap()
                .len(),
            2
        );
        assert_eq!(
            msg(extract_events(&doc(r#"[{"a":1}, 3]"#), None, None)),
            "Expected dict items in raw list at index 1, got int"
        );
        assert_eq!(
            msg(extract_events(&doc("3"), None, None)),
            "Without event_array_path, raw_response must be a dict or list, got int"
        );
    }

    #[test]
    fn array_path_results() {
        let raw = doc(r#"{"data": {"items": [{"id": 1}, {"id": 2}]}, "one": {"id": 9}, "s": 3}"#);
        assert_eq!(
            extract_events(&raw, Some("$.data.items"), None)
                .unwrap()
                .len(),
            2
        );
        assert_eq!(
            extract_events(&raw, Some("$.data.items[*]"), None)
                .unwrap()
                .len(),
            2
        );
        assert_eq!(extract_events(&raw, Some("$.one"), None).unwrap().len(), 1);
        assert!(
            extract_events(&raw, Some("$.nothing"), None)
                .unwrap()
                .is_empty()
        );
        assert_eq!(
            msg(extract_events(&raw, Some("$.s"), None)),
            "event_array_path must resolve to a dict or list of dicts; got int"
        );
        assert_eq!(
            msg(extract_events(&doc("1.5"), Some("$.a"), None)),
            "With event_array_path, raw_response must be a dict or list root, got float"
        );
        assert_eq!(
            msg(extract_events(&doc(r#"{"a":[1]}"#), Some("$.a"), None)),
            "event_array_path list result: expected dict at index 0, got int"
        );
    }

    #[test]
    fn event_root_path_selects_one_object_per_event() {
        let raw = doc(r#"[{"w": {"id": 1}}, {"w": {"id": 2}}]"#);
        let events = extract_events(&raw, None, Some("$.w")).unwrap();
        assert_eq!(events, vec![doc(r#"{"id":1}"#), doc(r#"{"id":2}"#)]);
        assert_eq!(
            msg(extract_events(&doc(r#"[{"w": 1}]"#), None, Some("$.w"))),
            "event_root_path must resolve to an object/dict per event; event index 0 resolved to int"
        );
        assert_eq!(
            msg(extract_events(&doc(r#"[{"a": 1}]"#), None, Some("$.w"))),
            "event_root_path did not match event item at index 0: $.w"
        );
        assert_eq!(
            msg(extract_events(
                &doc(r#"[{"w": [{"x":1},{"x":2}]}]"#),
                None,
                Some("$.w[*]")
            )),
            "event_root_path must resolve to exactly one value per event; event index 0 matched 2 values"
        );
    }

    #[test]
    fn invalid_array_path_is_a_parser_error() {
        let err = extract_events(&doc("{}"), Some("$["), None).unwrap_err();
        assert_eq!(err.kind, crate::ErrorKind::Parser);
    }
}
