//! Strip internal (`__`-prefixed) keys from delivery-bound events.

use drc_core::{Map, Value, new_map};

/// The event without any `__`-prefixed key at any depth (`__rules`,
/// `__computed`, `__enrichment_meta`, ...). Untouched subtrees are shared.
#[must_use]
pub fn sanitize_delivery_event(event: &Value) -> Value {
    strip(event).unwrap_or_else(|| event.clone())
}

/// `Some(cleaned)` when `value` contains an internal key, else `None`.
fn strip(value: &Value) -> Option<Value> {
    match value {
        Value::Object(map) => strip_map(map).map(Value::object),
        Value::Array(items) => {
            let mut changed: Option<Vec<Value>> = None;
            for (i, item) in items.iter().enumerate() {
                if let Some(clean) = strip(item) {
                    changed
                        .get_or_insert_with(|| items[..i].to_vec())
                        .push(clean);
                } else if let Some(out) = changed.as_mut() {
                    out.push(item.clone());
                }
            }
            changed.map(Value::array)
        }
        _ => None,
    }
}

fn strip_map(map: &Map) -> Option<Map> {
    let mut changed: Option<Map> = None;
    for (i, (key, item)) in map.iter().enumerate() {
        if key.starts_with("__") {
            changed.get_or_insert_with(|| prefix(map, i));
            continue;
        }
        match strip(item) {
            Some(clean) => {
                changed
                    .get_or_insert_with(|| prefix(map, i))
                    .insert(key.clone(), clean);
            }
            None => {
                if let Some(out) = changed.as_mut() {
                    out.insert(key.clone(), item.clone());
                }
            }
        }
    }
    changed
}

fn prefix(map: &Map, end: usize) -> Map {
    let mut out = new_map();
    for (k, v) in map.iter().take(end) {
        out.insert(k.clone(), v.clone());
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use drc_core::json;

    #[test]
    fn strips_internal_keys_everywhere() {
        let ev = json::parse(
            r#"{"a":1,"__rules":{},"b":[{"__x":1,"y":2},3],"c":{"__p":0,"d":{"e":1}}}"#,
        )
        .unwrap();
        let out = sanitize_delivery_event(&ev);
        assert_eq!(
            json::dumps_compact(&out).unwrap(),
            r#"{"a":1,"b":[{"y":2},3],"c":{"d":{"e":1}}}"#
        );
        let clean = json::parse(r#"{"a":[1,{"b":2}]}"#).unwrap();
        assert!(sanitize_delivery_event(&clean).ptr_eq(&clean));
    }
}
