//! Unknown-field pass-through for basic JSONPath mapping.
//!
//! After the mapped fields are extracted, the unmapped part of the source
//! structure is preserved:
//!
//! * top-level keys that were not consumed,
//! * nested siblings inside partially mapped objects,
//! * array elements that are only partially mapped.
//!
//! All selections are resolved against the *original* event before anything is
//! removed, so parent deletion, overlapping paths and array-index shifts
//! cannot change which source fields count as mapped. Only containers on a
//! consumed path are pruned when they become empty; unrelated empty
//! containers stay.

use std::collections::{BTreeMap, HashSet};
use std::sync::Arc;

use drc_core::{Value, pystr};
use drc_jsonpath::{JsonPath, Seg};

use crate::error::{PlaneError, Result};
use crate::paths;

/// One concrete step of a materialized path (negative indices already resolved).
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
enum Tok {
    Key(Arc<str>),
    Idx(usize),
}

/// Compiled pass-through configuration for one mapping.
#[derive(Debug, Clone)]
pub struct PassThrough {
    /// A path of `$` or blank maps the whole event: nothing is left over.
    whole_event: bool,
    sources: Vec<JsonPath>,
}

impl PassThrough {
    /// Compile the mapping source paths (as persisted, un-normalized).
    pub fn compile<'a>(source_paths: impl IntoIterator<Item = &'a str>) -> Result<Self> {
        let mut whole_event = false;
        let mut sources = Vec::new();
        for path in source_paths {
            let stripped = pystr::strip(path);
            if stripped == "$" || stripped.is_empty() {
                whole_event = true;
            }
            sources.push(paths::compile(Some(path))?);
        }
        Ok(Self {
            whole_event,
            sources,
        })
    }

    /// Merge the unmapped source structure into `output` (non-mutating merge).
    pub fn merge(&self, event: &Value, output: Value) -> Result<Value> {
        if event.as_object().is_none() || self.whole_event {
            return Ok(output);
        }
        let residual = self.residual(event)?;
        if !residual.truthy() {
            return Ok(output);
        }
        Ok(deep_merge(output, &residual))
    }

    /// The event minus every field selected by the mapping paths.
    pub fn residual(&self, event: &Value) -> Result<Value> {
        let selected = selected_concrete_paths(event, &self.sources)?;
        let mut residual = event.clone();
        apply_selected_removals(&mut residual, &selected);
        Ok(residual)
    }
}

/// Resolve the first match of each path to concrete, in-bounds tokens.
fn selected_concrete_paths(event: &Value, sources: &[JsonPath]) -> Result<Vec<Vec<Tok>>> {
    let mut seen: HashSet<Vec<Tok>> = HashSet::new();
    let mut ordered = Vec::new();
    for expr in sources {
        // Basic mapping consumes only the first match of a path.
        if let Some(first) = paths::find_first(expr, event)? {
            let tokens = concrete_tokens(&first.path, event)?;
            if seen.insert(tokens.clone()) {
                ordered.push(tokens);
            }
        }
    }
    Ok(ordered)
}

fn concrete_tokens(path: &[Seg], event: &Value) -> Result<Vec<Tok>> {
    let mut tokens = Vec::with_capacity(path.len());
    let mut node = event;
    for seg in path {
        match seg {
            Seg::Field(key) => {
                let Some(next) = node.get(key) else {
                    return Err(PlaneError::value(
                        "JSONPath materialized field was not found",
                    ));
                };
                node = next;
                tokens.push(Tok::Key(Arc::clone(key)));
            }
            Seg::Index(index) => {
                let Some(items) = node.as_array() else {
                    return Err(PlaneError::value(
                        "JSONPath materialized index is not an array",
                    ));
                };
                let len = i64::try_from(items.len()).unwrap_or(i64::MAX);
                let resolved = if *index >= 0 { *index } else { len + *index };
                if !(0..len).contains(&resolved) {
                    return Err(PlaneError::value(
                        "JSONPath materialized index is out of bounds",
                    ));
                }
                let resolved = usize::try_from(resolved).unwrap_or_default();
                node = &items[resolved];
                tokens.push(Tok::Idx(resolved));
            }
        }
    }
    Ok(tokens)
}

/// Selected paths as a prefix tree, so removal and pruning is one traversal.
#[derive(Default)]
struct Trie {
    terminal: bool,
    keys: BTreeMap<Arc<str>, Trie>,
    indexes: BTreeMap<usize, Trie>,
}

impl Trie {
    fn insert(&mut self, tokens: &[Tok]) {
        let mut node = self;
        for tok in tokens {
            node = match tok {
                Tok::Key(k) => node.keys.entry(Arc::clone(k)).or_default(),
                Tok::Idx(i) => node.indexes.entry(*i).or_default(),
            };
        }
        node.terminal = true;
    }
}

fn is_empty_container(value: &Value) -> bool {
    match value {
        Value::Object(m) => m.is_empty(),
        Value::Array(a) => a.is_empty(),
        _ => false,
    }
}

fn prune(value: &mut Value, trie: &Trie) {
    match value {
        Value::Object(_) => {
            let map = value.object_mut().expect("object");
            for (key, child) in &trie.keys {
                let Some(entry) = map.get_mut(key) else {
                    continue;
                };
                if child.terminal {
                    map.shift_remove(key);
                    continue;
                }
                prune(entry, child);
                if is_empty_container(entry) {
                    map.shift_remove(key);
                }
            }
        }
        Value::Array(_) => {
            let items = value.array_mut().expect("array");
            // Highest index first so earlier removals never shift later targets.
            for (&idx, child) in trie.indexes.iter().rev() {
                if idx >= items.len() {
                    continue;
                }
                if child.terminal {
                    items.remove(idx);
                    continue;
                }
                prune(&mut items[idx], child);
                if is_empty_container(&items[idx]) {
                    items.remove(idx);
                }
            }
        }
        _ => {}
    }
}

fn apply_selected_removals(root: &mut Value, selected: &[Vec<Tok>]) {
    if selected.is_empty() {
        return;
    }
    if selected.iter().any(Vec::is_empty) {
        // The whole event was selected.
        if let Some(map) = root.object_mut() {
            map.clear();
        }
        return;
    }
    let mut trie = Trie::default();
    for tokens in selected {
        trie.insert(tokens);
    }
    prune(root, &trie);
}

/// Merge `residual` into `output` without overwriting existing output values.
fn deep_merge(mut output: Value, residual: &Value) -> Value {
    merge_into(&mut output, residual);
    output
}

fn merge_into(target: &mut Value, source: &Value) {
    let (Some(source_map), true) = (source.as_object(), target.as_object().is_some()) else {
        return;
    };
    let target_map = target.object_mut().expect("object");
    for (key, src_val) in source_map {
        match target_map.get_mut(key) {
            None => {
                target_map.insert(Arc::clone(key), src_val.clone());
            }
            Some(tgt_val) => match (&*tgt_val, src_val) {
                (Value::Object(_), Value::Object(_)) => merge_into(tgt_val, src_val),
                (Value::Array(_), Value::Array(_)) => merge_arrays(tgt_val, src_val),
                _ => {}
            },
        }
    }
}

fn merge_arrays(target: &mut Value, source: &Value) {
    let Some(source_items) = source.as_array() else {
        return;
    };
    let target_items = target.array_mut().expect("array");
    for (idx, src_item) in source_items.iter().enumerate() {
        if idx >= target_items.len() {
            target_items.push(src_item.clone());
            continue;
        }
        let tgt_item = &mut target_items[idx];
        match (&*tgt_item, src_item) {
            (Value::Object(_), Value::Object(_)) => merge_into(tgt_item, src_item),
            (Value::Array(_), Value::Array(_)) => merge_arrays(tgt_item, src_item),
            _ => {}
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

    fn residual(event: &str, paths: &[&str]) -> Value {
        PassThrough::compile(paths.iter().copied())
            .unwrap()
            .residual(&doc(event))
            .unwrap()
    }

    #[test]
    fn consumed_top_level_key_is_removed() {
        assert_eq!(residual(r#"{"a":1,"b":2}"#, &["$.a"]), doc(r#"{"b":2}"#));
    }

    #[test]
    fn emptied_parents_on_the_consumed_path_are_pruned() {
        assert_eq!(
            residual(r#"{"a":{"b":1},"c":{}}"#, &["$.a.b"]),
            doc(r#"{"c":{}}"#)
        );
        assert_eq!(
            residual(r#"{"a":{"b":1,"x":2}}"#, &["$.a.b"]),
            doc(r#"{"a":{"x":2}}"#)
        );
    }

    #[test]
    fn negative_and_overlapping_indexes_resolve_against_the_original() {
        assert_eq!(
            residual(r#"{"l":[1,2,3]}"#, &["$.l[-1]", "$.l[0]"]),
            doc(r#"{"l":[2]}"#)
        );
        assert_eq!(
            residual(r#"{"l":[{"x":1},{"y":2}]}"#, &["$.l[1].y", "$.l[0]"]),
            doc("{}")
        );
    }

    #[test]
    fn selecting_the_whole_event_leaves_nothing() {
        assert_eq!(residual(r#"{"a":1}"#, &["$.a", "$"]), doc("{}"));
    }

    #[test]
    fn unmatched_paths_remove_nothing() {
        assert_eq!(residual(r#"{"a":1}"#, &["$.zzz"]), doc(r#"{"a":1}"#));
    }

    #[test]
    fn merge_never_overwrites_output_and_extends_arrays() {
        let pt = PassThrough::compile(["$.a"]).unwrap();
        let event = doc(r#"{"a":1,"b":{"k":1,"j":2},"l":[{"x":1},{"y":2}],"name":"src"}"#);
        let output = doc(r#"{"name":"mapped","b":{"k":"keep"},"l":[{"x":"keep"}]}"#);
        let merged = pt.merge(&event, output).unwrap();
        assert_eq!(
            merged,
            doc(r#"{"name":"mapped","b":{"k":"keep","j":2},"l":[{"x":"keep"},{"y":2}]}"#)
        );
    }

    #[test]
    fn whole_event_mapping_skips_pass_through() {
        let pt = PassThrough::compile(["$"]).unwrap();
        let out = doc(r#"{"m":1}"#);
        assert_eq!(pt.merge(&doc(r#"{"a":1}"#), out.clone()).unwrap(), out);
    }
}
