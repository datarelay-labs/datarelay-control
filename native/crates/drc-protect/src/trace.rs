//! Where the values of a source field end up after a Transform.
//!
//! A protection rule names one field. A Transform can give that field another
//! name, copy it, or build it into a text (full-event JSONata or Regex,
//! calculated fields). The rule has to follow, so the values at the rule's path
//! are searched in the transformed event and the paths that carry them are
//! returned. Paths use the schema spelling (`$.items[].email`, `$.tags[]`).

use drc_core::Value;

use crate::detect::append_field_path;
use crate::engine::collect_leaf_values;
use crate::host::{HostScalar, HostTable};
use crate::path::{self, Seg};
use crate::text;

/// Shorter values must match a whole output value, never a part of a text.
const MIN_EMBEDDED_CHARS: usize = 6;
/// One character or digit says nothing about where a value came from.
const MIN_VALUE_CHARS: usize = 2;

/// Comparable text of a scalar; `None` for null, booleans and containers.
fn scalar_text(value: &Value, host: &HostTable) -> Option<(String, bool)> {
    let (text, is_string) = match value {
        Value::Str(s) => (s.to_string(), true),
        Value::Int(i) => (i.to_string(), false),
        Value::BigInt(i) => (i.to_string(), false),
        Value::Float(f) => (f.to_string(), false),
        Value::Opaque(o) => match host.kind(o) {
            HostScalar::Str(cps) => (text::to_string_lossy(cps), true),
            HostScalar::Int(s) | HostScalar::Float(s) => (s.clone(), false),
            HostScalar::Other => return None,
        },
        Value::Null | Value::Bool(_) | Value::Array(_) | Value::Object(_) => return None,
    };
    Some((text.trim().to_lowercase(), is_string))
}

fn collect_texts(value: &Value, host: &HostTable, out: &mut Vec<(String, usize)>) {
    match value {
        Value::Array(items) => items.iter().for_each(|v| collect_texts(v, host, out)),
        Value::Object(map) => map.iter().for_each(|(_, v)| collect_texts(v, host, out)),
        _ => {
            if let Some((text, _)) = scalar_text(value, host) {
                let chars = text.chars().count();
                if chars >= MIN_VALUE_CHARS && !out.iter().any(|(known, _)| *known == text) {
                    out.push((text, chars));
                }
            }
        }
    }
}

struct Search<'a> {
    host: &'a HostTable,
    /// Per query path: the values to look for in the current event.
    needles: Vec<Vec<(String, usize)>>,
    found: Vec<Vec<String>>,
}

impl Search<'_> {
    /// `origin` is the source event's value at the same place. A value that the
    /// Transform left where it was belongs to its own field, not to a copy.
    fn walk(&mut self, value: &Value, origin: Option<&Value>, path: &str) {
        match value {
            Value::Object(map) => {
                for (key, child) in map.iter() {
                    let child_path = append_field_path(path, key);
                    self.walk(child, origin.and_then(|o| o.get(key)), &child_path);
                }
            }
            Value::Array(items) => {
                let child_path = format!("{path}[]");
                let origins = origin.and_then(Value::as_array);
                for (index, item) in items.iter().enumerate() {
                    self.walk(item, origins.and_then(|o| o.get(index)), &child_path);
                }
            }
            _ => {
                if origin == Some(value) {
                    return;
                }
                let Some((text, is_string)) = scalar_text(value, self.host) else {
                    return;
                };
                for (needles, found) in self.needles.iter().zip(&mut self.found) {
                    let hit = needles.iter().any(|(needle, chars)| {
                        *needle == text
                            || (is_string && *chars >= MIN_EMBEDDED_CHARS && text.contains(needle))
                    });
                    if hit && !found.iter().any(|known| known == path) {
                        found.push(path.to_owned());
                    }
                }
            }
        }
    }
}

/// The events of one batch around a Transform, index by index.
pub struct TraceBatch<'a> {
    /// Before the Transform.
    pub source: &'a [Value],
    /// After the shared Transform, when the Route has its own one.
    pub shared: &'a [Value],
    /// After the Transform.
    pub output: &'a [Value],
}

/// Which events a queried path names a field of.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Space {
    Source,
    Shared,
    Output,
}

/// For every query, the output paths that carry its field. A path that still
/// exists in the output comes first in its own list.
#[must_use]
pub fn trace_fields(
    batch: &TraceBatch<'_>,
    queries: &[(Space, String)],
    host: &HostTable,
) -> Vec<Vec<String>> {
    let segments: Vec<Vec<Seg>> = queries
        .iter()
        .map(|(_, p)| path::parse_protection_path(p).unwrap_or_default())
        .collect();
    let values_at = |event: &Value, segs: &[Seg]| {
        let mut out = Vec::new();
        collect_leaf_values(event, segs, 0, &mut out);
        out
    };
    let found = queries
        .iter()
        .zip(&segments)
        .map(|((_, path), segs)| {
            let present = batch.output.iter().any(|e| !values_at(e, segs).is_empty());
            if present {
                vec![path.clone()]
            } else {
                Vec::new()
            }
        })
        .collect();
    let mut search = Search {
        host,
        needles: Vec::new(),
        found,
    };
    let count = batch.output.len();
    for (index, output) in batch.output.iter().enumerate() {
        search.needles = queries
            .iter()
            .zip(&segments)
            .map(|((space, _), segs)| {
                let named = match space {
                    Space::Source => batch.source,
                    Space::Shared => batch.shared,
                    Space::Output => batch.output,
                };
                // Without a one-to-one relation any event may be the origin.
                let named = if named.len() == count {
                    &named[index..=index]
                } else {
                    named
                };
                let mut texts = Vec::new();
                for event in named {
                    for value in values_at(event, segs) {
                        collect_texts(&value, host, &mut texts);
                    }
                }
                texts
            })
            .collect();
        if search.needles.iter().any(|n| !n.is_empty()) {
            let origin = if batch.source.len() == count {
                batch.source.get(index)
            } else {
                None
            };
            search.walk(output, origin, "$");
        }
    }
    search.found
}

#[cfg(test)]
mod tests {
    use super::*;
    use drc_core::json;

    fn trace(source: &str, paths: &[&str], output: &str) -> Vec<Vec<String>> {
        let source = [json::parse(source).unwrap()];
        let output = [json::parse(output).unwrap()];
        let queries: Vec<(Space, String)> = paths
            .iter()
            .map(|p| (Space::Source, (*p).to_owned()))
            .collect();
        let batch = TraceBatch {
            source: &source,
            shared: &[],
            output: &output,
        };
        trace_fields(&batch, &queries, &HostTable::default())
    }

    #[test]
    fn follows_renamed_copied_and_embedded_values() {
        let got = trace(
            r#"{"card":4111111111111111,"email":"A@b.example","status":"active"}"#,
            &["$.card", "$.email", "$.status"],
            r#"{"pan":"4111111111111111","email":"A@b.example","o":{"m":["a@B.example"]},
                "note":"by A@b.example","status":"active","state":"inactive"}"#,
        );
        assert_eq!(got[0], ["$.pan"]);
        assert_eq!(got[1], ["$.email", "$.o.m[]", "$.note"]);
        assert_eq!(got[2], ["$.status", "$.state"]);
    }

    #[test]
    fn equal_values_of_untouched_fields_are_not_copies() {
        let got = trace(
            r#"{"a":"same-value","b":"same-value","n":1,"f":true}"#,
            &["$.a", "$.n", "$.f"],
            r#"{"b":"same-value","version":1,"g":true}"#,
        );
        assert_eq!(got, [Vec::<String>::new(), Vec::new(), Vec::new()]);
    }

    #[test]
    fn follows_values_inside_lists() {
        let got = trace(
            r#"{"items":[{"k":1},{"mail":"x@y.example"}],"tags":["secret-tag"]}"#,
            &["$.items[].mail", "$.tags[]"],
            r#"{"rows":[{"k":1},{"mail":"x@y.example"}],"first":"secret-tag","a b":["secret-tag"]}"#,
        );
        assert_eq!(got[0], ["$.rows[].mail"]);
        assert_eq!(got[1], ["$.first", "$['a b'][]"]);
    }
}
