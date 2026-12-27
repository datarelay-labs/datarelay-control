//! Batch sensitive-field detection on enriched events (M5, M16.1).
//!
//! One pass over the batch collects the field-path inventory (with inferred
//! types) and the first string sample per path, then field-name and value
//! pattern rules are evaluated per path. Output order and content match the
//! original Python detector exactly.

use std::collections::{HashMap, HashSet};

use drc_core::Value;

use crate::host::{HostScalar, HostTable};
use crate::rules::{self, FieldNameRules, RuleHit};
use crate::text;

/// Coarse inferred value types (schema observation vocabulary).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FieldType {
    Null,
    Boolean,
    Integer,
    Number,
    String,
    Object,
    Array,
    Mixed,
}

impl FieldType {
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Null => "null",
            Self::Boolean => "boolean",
            Self::Integer => "integer",
            Self::Number => "number",
            Self::String => "string",
            Self::Object => "object",
            Self::Array => "array",
            Self::Mixed => "mixed",
        }
    }
}

/// Batch scan limits (`GDC_SENSITIVE_DETECTION_MAX_*`, each at least 1).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Limits {
    pub max_depth: i64,
    pub max_paths: usize,
    pub max_events: usize,
}

fn infer_type(value: &Value, host: &HostTable) -> FieldType {
    match value {
        Value::Null => FieldType::Null,
        Value::Bool(_) => FieldType::Boolean,
        Value::Int(_) | Value::BigInt(_) => FieldType::Integer,
        Value::Float(_) => FieldType::Number,
        Value::Str(_) => FieldType::String,
        Value::Object(_) => FieldType::Object,
        Value::Array(_) => FieldType::Array,
        Value::Opaque(o) => match host.kind(o) {
            HostScalar::Int(_) => FieldType::Integer,
            HostScalar::Float(_) => FieldType::Number,
            HostScalar::Str(_) | HostScalar::Other => FieldType::String,
        },
    }
}

fn merge_types(existing: Option<FieldType>, new: FieldType) -> FieldType {
    let Some(existing) = existing else { return new };
    if existing == new {
        return new;
    }
    if existing == FieldType::Mixed || new == FieldType::Mixed {
        return FieldType::Mixed;
    }
    let numeric = |t| matches!(t, FieldType::Integer | FieldType::Number);
    if numeric(existing) && numeric(new) {
        return FieldType::Number;
    }
    if existing == FieldType::Null {
        return new;
    }
    if new == FieldType::Null {
        return existing;
    }
    FieldType::Mixed
}

fn is_plain_member(key: &str) -> bool {
    let mut chars = key.chars();
    chars
        .next()
        .is_some_and(|c| c.is_ascii_alphabetic() || c == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

/// Legacy-compatible field path that preserves literal member identity: plain
/// ASCII names keep the dot spelling, anything else is bracket-quoted.
#[must_use]
pub fn append_field_path(parent: &str, key: &str) -> String {
    if is_plain_member(key) {
        return format!("{parent}.{key}");
    }
    let mut out = String::with_capacity(parent.len() + key.len() + 4);
    out.push_str(parent);
    out.push_str("['");
    for ch in key.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\'' => out.push_str("\\'"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if u32::from(c) < 32 => out.push_str(&format!("\\u{:04x}", u32::from(c))),
            c => out.push(c),
        }
    }
    out.push_str("']");
    out
}

/// Insertion-ordered path inventory with Python dict semantics.
#[derive(Debug, Default)]
struct PathTypes {
    order: Vec<String>,
    types: HashMap<String, FieldType>,
}

impl PathTypes {
    fn len(&self) -> usize {
        self.order.len()
    }

    fn merge(&mut self, path: &str, new: FieldType) {
        match self.types.get_mut(path) {
            Some(existing) => *existing = merge_types(Some(*existing), new),
            None => {
                self.types.insert(path.to_owned(), new);
                self.order.push(path.to_owned());
            }
        }
    }
}

struct PathWalker<'a> {
    limits: Limits,
    host: &'a HostTable,
}

impl PathWalker<'_> {
    fn walk(&self, value: &Value, path: &str, depth: i64, out: &mut PathTypes) {
        if out.len() >= self.limits.max_paths || depth > self.limits.max_depth {
            return;
        }
        let value_type = infer_type(value, self.host);
        out.merge(path, value_type);
        if out.len() >= self.limits.max_paths {
            return;
        }
        match value {
            Value::Object(map) => {
                for (key, child) in map.iter() {
                    self.walk(child, &append_field_path(path, key), depth + 1, out);
                    if out.len() >= self.limits.max_paths {
                        return;
                    }
                }
            }
            Value::Array(items) => {
                let array_path = format!("{path}[]");
                out.merge(&array_path, FieldType::Array);
                for item in items.iter() {
                    if let Value::Object(map) = item {
                        for (key, child) in map.iter() {
                            self.walk(child, &append_field_path(&array_path, key), depth + 1, out);
                            if out.len() >= self.limits.max_paths {
                                return;
                            }
                        }
                    } else {
                        self.walk(item, &format!("{array_path}[]"), depth + 1, out);
                        if out.len() >= self.limits.max_paths {
                            return;
                        }
                    }
                }
            }
            _ => {}
        }
    }

    fn collect_event(&self, event: &Value) -> PathTypes {
        let mut paths = PathTypes::default();
        match event {
            Value::Object(map) => {
                for (key, value) in map.iter() {
                    self.walk(value, &append_field_path("$", key), 0, &mut paths);
                    if paths.len() >= self.limits.max_paths {
                        break;
                    }
                }
            }
            other => self.walk(other, "$", 0, &mut paths),
        }
        paths
    }

    fn collect_events(&self, events: &[Value]) -> PathTypes {
        let mut merged = PathTypes::default();
        for event in events.iter().take(self.limits.max_events) {
            let per_event = self.collect_event(event);
            for path in &per_event.order {
                merged.merge(path, per_event.types[path]);
                if merged.len() >= self.limits.max_paths {
                    return merged;
                }
            }
        }
        merged
    }
}

/// Number of distinct field paths in the batch inventory (`paths_scanned`).
#[must_use]
pub fn count_paths(events: &[Value], limits: Limits, host: &HostTable) -> usize {
    PathWalker { limits, host }.collect_events(events).len()
}

fn string_text(value: &Value, host: &HostTable) -> Option<Vec<u32>> {
    match value {
        Value::Str(s) => Some(text::code_points(s)),
        Value::Opaque(o) => match host.kind(o) {
            HostScalar::Str(cps) => Some(cps.clone()),
            _ => None,
        },
        _ => None,
    }
}

struct SampleWalker<'a> {
    limits: Limits,
    host: &'a HostTable,
    samples: HashMap<String, Vec<u32>>,
}

impl SampleWalker<'_> {
    fn full(&self) -> bool {
        self.samples.len() >= self.limits.max_paths
    }

    /// Keep the first text of a path, or the first one that is sensitive by its value:
    /// one harmless value must not hide a later sensitive one.
    fn add(&mut self, path: &str, cps: Vec<u32>) {
        match self.samples.get_mut(path) {
            None => {
                self.samples.insert(path.to_owned(), cps);
            }
            Some(known)
                if !rules::value_pattern_match(known) && rules::value_pattern_match(&cps) =>
            {
                *known = cps;
            }
            Some(_) => {}
        }
    }

    fn walk(&mut self, value: &Value, path: &str, depth: i64) {
        if self.full() || depth > self.limits.max_depth {
            return;
        }
        if let Some(cps) = string_text(value, self.host) {
            self.add(path, cps);
            return;
        }
        match value {
            Value::Object(map) => {
                for (key, child) in map.iter() {
                    self.walk(child, &append_field_path(path, key), depth + 1);
                    if self.full() {
                        return;
                    }
                }
            }
            Value::Array(items) => {
                let array_path = format!("{path}[]");
                for item in items.iter() {
                    if let Value::Object(map) = item {
                        for (key, child) in map.iter() {
                            self.walk(child, &append_field_path(&array_path, key), depth + 1);
                        }
                    } else {
                        self.walk(item, &format!("{array_path}[]"), depth + 1);
                    }
                    if self.full() {
                        return;
                    }
                }
            }
            _ => {}
        }
    }

    fn collect(mut self, events: &[Value]) -> HashMap<String, Vec<u32>> {
        for event in events.iter().take(self.limits.max_events) {
            let Value::Object(map) = event else {
                self.walk(event, "$", 0);
                continue;
            };
            for (key, value) in map.iter() {
                self.walk(value, &append_field_path("$", key), 0);
                if self.full() {
                    break;
                }
            }
        }
        self.samples
    }
}

/// One sensitive-field hit for a batch.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Hit {
    pub field_path: String,
    pub inferred_type: &'static str,
    pub rule: RuleHit,
}

/// Configured batch detector.
#[derive(Debug, Clone, Default)]
pub struct Detector {
    pub field_rules: FieldNameRules,
}

impl Detector {
    /// Evaluate field-name and pattern rules for one run's events.
    /// Returns the hits and the number of distinct field paths scanned.
    #[must_use]
    pub fn detect(&self, events: &[Value], limits: Limits, host: &HostTable) -> (Vec<Hit>, usize) {
        if events.is_empty() {
            return (Vec::new(), 0);
        }
        let paths = PathWalker { limits, host }.collect_events(events);
        let samples = SampleWalker {
            limits,
            host,
            samples: HashMap::new(),
        }
        .collect(events);
        let mut sorted: Vec<&String> = paths.order.iter().collect();
        sorted.sort();
        let mut hits = Vec::new();
        let mut seen: HashSet<(String, &'static str)> = HashSet::new();
        for field_path in sorted {
            let inferred = paths.types[field_path];
            for rule in self.field_rules.evaluate(field_path) {
                if seen.insert((field_path.clone(), rule.sensitivity_class)) {
                    hits.push(Hit {
                        field_path: field_path.clone(),
                        inferred_type: inferred.as_str(),
                        rule,
                    });
                }
            }
            if matches!(inferred, FieldType::String | FieldType::Mixed) {
                let sample = samples.get(field_path.as_str()).map(Vec::as_slice);
                if let Some(rule) = rules::evaluate_pattern_rules(field_path, "string", sample) {
                    if seen.insert((field_path.clone(), rule.sensitivity_class)) {
                        hits.push(Hit {
                            field_path: field_path.clone(),
                            inferred_type: inferred.as_str(),
                            rule,
                        });
                    }
                }
            }
        }
        (hits, paths.len())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use drc_core::json;

    const LIMITS: Limits = Limits {
        max_depth: 8,
        max_paths: 500,
        max_events: 50,
    };

    fn detector() -> Detector {
        Detector {
            field_rules: FieldNameRules::new(["password", "token"].map(String::from)),
        }
    }

    #[test]
    fn detects_field_names_and_patterns_sorted() {
        let events = vec![
            json::parse(r#"{"password":"x","contact":{"email":"a@b.co"},"items":[{"token":"t"}]}"#)
                .unwrap(),
        ];
        let (hits, scanned) = detector().detect(&events, LIMITS, &HostTable::default());
        let got: Vec<(&str, &str, &str)> = hits
            .iter()
            .map(|h| {
                (
                    h.field_path.as_str(),
                    h.inferred_type,
                    h.rule.matched_rule.as_str(),
                )
            })
            .collect();
        assert_eq!(
            got,
            vec![
                ("$.contact.email", "string", "pii.leaf.email"),
                ("$.items[].token", "string", "secret.leaf.token"),
                ("$.password", "string", "secret.leaf.password"),
            ]
        );
        assert_eq!(scanned, 6);
    }

    #[test]
    fn finds_sensitive_values_behind_harmless_ones() {
        let events = vec![
            json::parse(
                r#"{"note":"ok","x-ref":"4111 1111 1111 1111","m":1,
                    "l":["1","2","3","4111-1111-1111-1111"]}"#,
            )
            .unwrap(),
            json::parse(r#"{"note":"4111 1111 1111 1111","m":"4111 1111 1111 1111","l":[]}"#)
                .unwrap(),
        ];
        let (hits, _) = detector().detect(&events, LIMITS, &HostTable::default());
        let got: Vec<&str> = hits.iter().map(|h| h.field_path.as_str()).collect();
        assert_eq!(got, ["$.l[][]", "$.m", "$.note", "$['x-ref']"]);
    }

    #[test]
    fn quoted_paths_and_type_merge() {
        let events = vec![
            json::parse(r#"{"a.b":1,"n":null,"v":[1,"x"]}"#).unwrap(),
            json::parse(r#"{"n":2.5,"v":[{"k":1}]}"#).unwrap(),
        ];
        let paths = PathWalker {
            limits: LIMITS,
            host: &HostTable::default(),
        }
        .collect_events(&events);
        let got: Vec<(String, &str)> = paths
            .order
            .iter()
            .map(|p| (p.clone(), paths.types[p].as_str()))
            .collect();
        assert_eq!(
            got,
            vec![
                ("$['a.b']".to_owned(), "integer"),
                ("$.n".to_owned(), "number"),
                ("$.v".to_owned(), "array"),
                ("$.v[]".to_owned(), "array"),
                ("$.v[][]".to_owned(), "mixed"),
                ("$.v[].k".to_owned(), "integer"),
            ]
        );
    }

    #[test]
    fn max_paths_truncates() {
        let events = vec![json::parse(r#"{"a":1,"b":2,"c":3}"#).unwrap()];
        let limits = Limits {
            max_paths: 2,
            ..LIMITS
        };
        assert_eq!(count_paths(&events, limits, &HostTable::default()), 2);
    }
}
