//! Dot-path field access for enrichment target fields (`metadata.severity`).

use std::sync::Arc;

use drc_core::{Map, Value, new_map, pystr};

/// Value at a dot path; `Null` when the path is missing (Python `None`).
#[must_use]
pub fn get_field_value(event: &Map, path: &str) -> Value {
    let key = pystr::strip(path);
    if key.is_empty() {
        return Value::Null;
    }
    if !key.contains('.') {
        return event.get(key).cloned().unwrap_or(Value::Null);
    }
    let mut parts = key.split('.');
    let first = parts.next().unwrap_or_default();
    let Some(mut cur) = event.get(first) else {
        return Value::Null;
    };
    for part in parts {
        match cur.as_object().and_then(|m| m.get(part)) {
            Some(next) => cur = next,
            None => return Value::Null,
        }
    }
    cur.clone()
}

/// `get_field_value(event, path)`, falling back to the literal top-level key
/// when the dot path resolves to nothing.
#[must_use]
pub fn resolve_field(event: &Map, path: &str) -> Value {
    let value = get_field_value(event, path);
    if value.is_null() {
        event.get(path).cloned().unwrap_or(Value::Null)
    } else {
        value
    }
}

/// True when `path` resolves to a present value (a `None` leaf counts).
#[must_use]
pub fn has_field_value(event: &Map, path: &str) -> bool {
    let key = pystr::strip(path);
    if key.is_empty() {
        return false;
    }
    if !key.contains('.') {
        return event.contains_key(key);
    }
    let parts: Vec<&str> = key.split('.').collect();
    let (last, parents) = parts.split_last().unwrap_or((&"", &[]));
    let mut cur = event;
    for part in parents {
        match cur.get(*part).and_then(Value::as_object) {
            Some(next) => cur = next,
            None => return false,
        }
    }
    cur.contains_key(*last)
}

fn is_ident_start(c: u8) -> bool {
    c.is_ascii_alphabetic() || c == b'_'
}

fn is_ident_char(c: u8) -> bool {
    c.is_ascii_alphanumeric() || c == b'_'
}

/// `^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$` without a leading `__`.
#[must_use]
pub fn is_valid_field_path(path: &str) -> bool {
    let key = pystr::strip(path);
    if key.is_empty() || key.starts_with("__") {
        return false;
    }
    key.split('.').all(|seg| {
        let b = seg.as_bytes();
        !b.is_empty() && is_ident_start(b[0]) && b[1..].iter().all(|&c| is_ident_char(c))
    })
}

/// Write `value` at a dot path, creating (or replacing non-dict) parents.
/// Returns false, without changing anything, for an invalid path.
pub fn set_field_value(event: &mut Map, path: &str, value: Value) -> bool {
    let key = pystr::strip(path);
    if !is_valid_field_path(key) {
        return false;
    }
    let parts: Vec<&str> = key.split('.').collect();
    set_in(event, &parts, value);
    true
}

fn set_in(map: &mut Map, parts: &[&str], value: Value) {
    let (head, rest) = parts.split_first().expect("valid path has a segment");
    if rest.is_empty() {
        map.insert(Arc::from(*head), value);
        return;
    }
    let slot = map.entry(Arc::from(*head)).or_insert(Value::Null);
    if slot.as_object().is_none() {
        *slot = Value::object(new_map());
    }
    if let Some(child) = slot.object_mut() {
        set_in(child, rest, value);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use drc_core::json;

    fn obj(src: &str) -> Map {
        json::parse(src).unwrap().as_object().unwrap().clone()
    }

    #[test]
    fn get_and_has() {
        let ev = obj(r#"{"a": {"b": null, "c": 1}, "x.y": 5, "s": "t"}"#);
        assert_eq!(get_field_value(&ev, " a.c "), Value::Int(1));
        assert_eq!(get_field_value(&ev, "a.b"), Value::Null);
        assert_eq!(get_field_value(&ev, "s.t"), Value::Null);
        assert_eq!(resolve_field(&ev, "x.y"), Value::Int(5));
        assert!(has_field_value(&ev, "a.b"));
        assert!(!has_field_value(&ev, "a.d"));
        assert!(!has_field_value(&ev, "s.t"));
        assert!(!has_field_value(&ev, "   "));
    }

    #[test]
    fn path_validation() {
        assert!(is_valid_field_path(" a.b_1 "));
        assert!(!is_valid_field_path("__x"));
        assert!(!is_valid_field_path("a..b"));
        assert!(!is_valid_field_path("a."));
        assert!(!is_valid_field_path("1a"));
        assert!(!is_valid_field_path("a-b"));
        assert!(!is_valid_field_path("\u{e9}"));
    }

    #[test]
    fn set_creates_parents_and_keeps_order() {
        let mut ev = obj(r#"{"a": 1, "b": "x", "c": 3}"#);
        assert!(set_field_value(&mut ev, "b.c", Value::Int(2)));
        assert!(set_field_value(&mut ev, "a", Value::Int(9)));
        assert!(!set_field_value(&mut ev, "b..c", Value::Int(2)));
        let keys: Vec<&str> = ev.keys().map(|k| k.as_ref()).collect();
        assert_eq!(keys, ["a", "b", "c"]);
        assert_eq!(
            json::dumps_compact(&Value::object(ev)).unwrap(),
            r#"{"a":9,"b":{"c":2},"c":3}"#
        );
    }
}
