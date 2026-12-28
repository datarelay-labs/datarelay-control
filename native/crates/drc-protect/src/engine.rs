//! Path-targeted protection engine for enriched event batches.
//!
//! Every event is processed in place on its own copy-on-write tree: a Route's
//! masking never leaks into another Route's events or into checkpoint copies.
//! Semantics follow the original Python engine exactly, including partial
//! application when a rule fails half-way through an event and the
//! fail-closed refusal of ambiguous legacy dotted paths.

use drc_core::Value;

use crate::host::HostTable;
use crate::modes::{self, MODE_DROP_FIELD, MODE_TOKENIZATION, TokenContext};
use crate::path::{self, PathError, Seg};
use crate::text::PyText;

/// One protection rule as resolved by the control plane.
#[derive(Debug, Clone)]
pub struct RuleSpec {
    pub field_path: String,
    pub mode: String,
    /// HMAC key derived by the control plane for the rule's stream.
    pub hmac_key: Vec<u8>,
    pub rule_id: Option<i64>,
}

/// A rule that could not be applied to one event.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FieldWarning {
    pub field_path: String,
    pub rule_id: Option<i64>,
    pub error_message: String,
}

/// Failure that aborts the whole batch (Python raised `ValueError` out of the engine).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EngineError(pub String);

impl From<PathError> for EngineError {
    fn from(e: PathError) -> Self {
        Self(e.0)
    }
}

/// Batch outcome.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct BatchOutcome {
    pub masked_field_applications: usize,
    pub warnings: Vec<FieldWarning>,
}

/// Rule with its path decoded once per batch.
struct Prepared<'a> {
    spec: &'a RuleSpec,
    segments: Result<Vec<Seg>, PathError>,
    flags: Option<Result<Vec<bool>, PathError>>,
}

impl<'a> Prepared<'a> {
    fn new(spec: &'a RuleSpec) -> Self {
        let segments = path::parse_protection_path(&spec.field_path);
        let flags = match &segments {
            Ok(segs) if !segs.is_empty() => Some(path::quoted_selector_flags(&spec.field_path)),
            _ => None,
        };
        Self {
            spec,
            segments,
            flags,
        }
    }

    fn warning(&self, message: impl Into<String>) -> FieldWarning {
        FieldWarning {
            field_path: self.spec.field_path.clone(),
            rule_id: self.spec.rule_id,
            error_message: message.into(),
        }
    }
}

/// True for the second of two wildcards. The schema spells an item that is itself
/// a value `$.tags[][]`, so the extra wildcard stands for the item.
fn is_item_wildcard(segs: &[Seg], i: usize) -> bool {
    i > 0 && segs[i - 1] == Seg::Wildcard
}

/// Values selected by `segments` (same traversal as masking).
pub(crate) fn collect_leaf_values(node: &Value, segs: &[Seg], i: usize, out: &mut Vec<Value>) {
    let Some(seg) = segs.get(i) else {
        // Only a trailing wildcard leads here: the list item is the target.
        if i > 0 {
            out.push(node.clone());
        }
        return;
    };
    let is_last = i == segs.len() - 1;
    match seg {
        Seg::Index(ix) => {
            let Some(item) = node
                .as_array()
                .and_then(|a| ix.resolve(a.len()).map(|k| &a[k]))
            else {
                return;
            };
            if is_last {
                out.push(item.clone());
            } else {
                collect_leaf_values(item, segs, i + 1, out);
            }
        }
        Seg::Wildcard => {
            if let Some(items) = node.as_array() {
                for item in items {
                    collect_leaf_values(item, segs, i + 1, out);
                }
            } else if is_item_wildcard(segs, i) {
                collect_leaf_values(node, segs, i + 1, out);
            }
        }
        Seg::Key(key) => {
            let Some(child) = node.get(key) else { return };
            if is_last {
                out.push(child.clone());
                return;
            }
            if segs[i + 1] == Seg::Wildcard {
                if let Some(items) = child.as_array() {
                    for item in items {
                        collect_leaf_values(item, segs, i + 2, out);
                    }
                }
                return;
            }
            if matches!(child, Value::Object(_) | Value::Array(_)) {
                collect_leaf_values(child, segs, i + 1, out);
            }
        }
    }
}

/// Remove below every list item, or the items themselves when only wildcards are left.
fn drop_items(items: &mut Vec<Value>, segs: &[Seg], i: usize) -> usize {
    if segs[i..].iter().all(|seg| *seg == Seg::Wildcard) {
        let removed = items.len();
        items.clear();
        return removed;
    }
    items.iter_mut().map(|item| drop_at(item, segs, i)).sum()
}

/// Remove the targets of `segments`, returning how many were removed.
fn drop_at(node: &mut Value, segs: &[Seg], i: usize) -> usize {
    let Some(seg) = segs.get(i) else { return 0 };
    let is_last = i == segs.len() - 1;
    match seg {
        Seg::Index(ix) => {
            let Some(k) = node.as_array().and_then(|a| ix.resolve(a.len())) else {
                return 0;
            };
            let items = node.array_mut().expect("checked array");
            if is_last {
                items.remove(k);
                1
            } else {
                drop_at(&mut items[k], segs, i + 1)
            }
        }
        Seg::Wildcard => match node.array_mut() {
            Some(items) => drop_items(items, segs, i + 1),
            None if is_item_wildcard(segs, i) => drop_at(node, segs, i + 1),
            None => 0,
        },
        Seg::Key(key) => {
            if !node
                .as_object()
                .is_some_and(|m| m.contains_key(key.as_str()))
            {
                return 0;
            }
            let map = node.object_mut().expect("checked object");
            if is_last {
                map.shift_remove(key.as_str());
                return 1;
            }
            let child = map.get_mut(key.as_str()).expect("checked key");
            if segs[i + 1] == Seg::Wildcard {
                return match child.array_mut() {
                    Some(items) => drop_items(items, segs, i + 2),
                    None => 0,
                };
            }
            drop_at(child, segs, i + 1)
        }
    }
}

struct ApplyCtx<'a> {
    mode: &'a str,
    hmac_key: &'a [u8],
    field_path: &'a str,
    tokens: TokenContext<'a>,
}

fn apply_value(
    slot: &mut Value,
    ctx: &ApplyCtx<'_>,
    host: &mut HostTable,
) -> Result<usize, String> {
    let masked = modes::apply_mode(
        slot,
        ctx.mode,
        ctx.hmac_key,
        ctx.field_path,
        ctx.tokens,
        host,
    )?;
    *slot = masked;
    Ok(1)
}

fn sum_items(
    items: &mut [Value],
    segs: &[Seg],
    i: usize,
    ctx: &ApplyCtx<'_>,
    host: &mut HostTable,
) -> Result<usize, String> {
    let mut total = 0;
    for item in items {
        total += apply_at(item, segs, i, ctx, host)?;
    }
    Ok(total)
}

/// Mask the targets of `segments` in place. On error the mutations already made
/// stay applied, exactly like the in-place Python traversal.
fn apply_at(
    node: &mut Value,
    segs: &[Seg],
    i: usize,
    ctx: &ApplyCtx<'_>,
    host: &mut HostTable,
) -> Result<usize, String> {
    let Some(seg) = segs.get(i) else {
        // Only a trailing wildcard leads here: the list item is the target.
        return if i > 0 {
            apply_value(node, ctx, host)
        } else {
            Ok(0)
        };
    };
    let is_last = i == segs.len() - 1;
    match seg {
        Seg::Index(ix) => {
            let Some(k) = node.as_array().and_then(|a| ix.resolve(a.len())) else {
                return Ok(0);
            };
            let items = node.array_mut().expect("checked array");
            if is_last {
                apply_value(&mut items[k], ctx, host)
            } else {
                apply_at(&mut items[k], segs, i + 1, ctx, host)
            }
        }
        Seg::Wildcard => match node.array_mut() {
            Some(items) => sum_items(items, segs, i + 1, ctx, host),
            None if is_item_wildcard(segs, i) => apply_at(node, segs, i + 1, ctx, host),
            None => Ok(0),
        },
        Seg::Key(key) => {
            if !node
                .as_object()
                .is_some_and(|m| m.contains_key(key.as_str()))
            {
                return Ok(0);
            }
            let map = node.object_mut().expect("checked object");
            let child = map.get_mut(key.as_str()).expect("checked key");
            if is_last {
                return apply_value(child, ctx, host);
            }
            if segs[i + 1] == Seg::Wildcard {
                return match child.array_mut() {
                    Some(items) => sum_items(items, segs, i + 2, ctx, host),
                    None => Ok(0),
                };
            }
            if matches!(child, Value::Object(_) | Value::Array(_)) {
                apply_at(child, segs, i + 1, ctx, host)
            } else {
                Ok(0)
            }
        }
    }
}

fn could_alias(node: &Value, segs: &[Seg], flags: &[bool], index: usize) -> bool {
    let Some(head) = segs.get(index) else {
        return false;
    };
    match head {
        Seg::Wildcard => node.as_array().is_some_and(|items| {
            items
                .iter()
                .any(|item| could_alias(item, segs, flags, index + 1))
        }),
        Seg::Index(ix) => node
            .as_array()
            .and_then(|a| ix.resolve(a.len()).map(|k| &a[k]))
            .is_some_and(|item| could_alias(item, segs, flags, index + 1)),
        Seg::Key(key) => {
            let Some(map) = node.as_object() else {
                return false;
            };
            if !flags[index] {
                // Only adjacent unquoted dotted selectors could have been generated
                // by the historical lossy field-path walker.
                let mut joined = String::new();
                let mut parts = 0;
                for offset in index..segs.len() {
                    let Seg::Key(part) = &segs[offset] else { break };
                    if flags[offset] {
                        break;
                    }
                    if parts > 0 {
                        joined.push('.');
                    }
                    joined.push_str(part);
                    parts += 1;
                    if parts >= 2 && map.contains_key(joined.as_str()) {
                        return true;
                    }
                }
            }
            map.get(key.as_str())
                .is_some_and(|child| could_alias(child, segs, flags, index + 1))
        }
    }
}

/// Detect lossy historical unquoted paths that could alias a literal dotted key.
///
/// A stored legacy path like `$.user.email` may come from a literal key
/// `"user.email"` or from nested `user` -> `email`. If either could match, the
/// engine never guesses and never silently delivers data.
fn legacy_path_has_literal_dotted_member(
    event: &Value,
    prepared: &Prepared<'_>,
    segs: &[Seg],
) -> Result<bool, EngineError> {
    let flags = match &prepared.flags {
        Some(Ok(flags)) => flags,
        Some(Err(e)) => return Err(e.clone().into()),
        None => {
            return Err(EngineError(
                "Protection selector boundary mismatch".to_owned(),
            ));
        }
    };
    if flags.len() != segs.len() {
        return Err(EngineError(
            "Protection selector boundary mismatch".to_owned(),
        ));
    }
    Ok(could_alias(event, segs, flags, 0))
}

const AMBIGUOUS_LEGACY_PATH: &str = "ambiguous legacy field path: literal dotted member could bypass protection; use explicit quoted selector";

fn apply_prepared(
    event: &mut Value,
    prepared: &Prepared<'_>,
    tokens: TokenContext<'_>,
    host: &mut HostTable,
) -> Result<(usize, Option<FieldWarning>), EngineError> {
    let segs = match &prepared.segments {
        Ok(segs) => segs,
        Err(e) => return Ok((0, Some(prepared.warning(e.0.clone())))),
    };
    if segs.is_empty() {
        return Ok((0, Some(prepared.warning("empty field_path segments"))));
    }
    if legacy_path_has_literal_dotted_member(event, prepared, segs)? {
        return Ok((0, Some(prepared.warning(AMBIGUOUS_LEGACY_PATH))));
    }
    let spec = prepared.spec;
    if spec.mode == MODE_DROP_FIELD {
        return Ok((drop_at(event, segs, 0), None));
    }
    let ctx = ApplyCtx {
        mode: &spec.mode,
        hmac_key: &spec.hmac_key,
        field_path: &spec.field_path,
        tokens,
    };
    match apply_at(event, segs, 0, &ctx, host) {
        Ok(count) => Ok((count, None)),
        Err(message) => Ok((0, Some(prepared.warning(message)))),
    }
}

/// Apply `rules` (in order) to every event. Events must be objects; the caller
/// keeps non-object events untouched.
pub fn protect_events(
    events: &mut [Value],
    rules: &[RuleSpec],
    tokens: TokenContext<'_>,
    host: &mut HostTable,
) -> Result<BatchOutcome, EngineError> {
    let prepared: Vec<Prepared<'_>> = rules.iter().map(Prepared::new).collect();
    let mut outcome = BatchOutcome::default();
    for event in events.iter_mut() {
        for rule in &prepared {
            let (applied, warning) = apply_prepared(event, rule, tokens, host)?;
            outcome.masked_field_applications += applied;
            if let Some(w) = warning {
                outcome.warnings.push(w);
            }
        }
    }
    Ok(outcome)
}

/// A tokenization target: rule path and canonical value.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TokenTarget {
    pub field_path: String,
    pub original_value: PyText,
}

/// Gather distinct tokenization values across a batch before the vault lookup.
///
/// `rules` are `(field_path, mode, enabled)`; only enabled tokenization rules count.
/// Ambiguous legacy paths are skipped: no token is ever minted for a value that
/// Protection will refuse on the final Route output.
pub fn collect_tokenization_targets(
    events: &[Value],
    rules: &[(String, String, bool)],
    host: &HostTable,
) -> Result<Vec<TokenTarget>, EngineError> {
    let specs: Vec<RuleSpec> = rules
        .iter()
        .filter(|(_, mode, enabled)| *enabled && mode == MODE_TOKENIZATION)
        .map(|(field_path, mode, _)| RuleSpec {
            field_path: field_path.clone(),
            mode: mode.clone(),
            hmac_key: Vec::new(),
            rule_id: None,
        })
        .collect();
    if specs.is_empty() {
        return Ok(Vec::new());
    }
    let prepared: Vec<Prepared<'_>> = specs.iter().map(Prepared::new).collect();
    let mut seen_set = std::collections::HashSet::new();
    let mut items = Vec::new();
    for event in events {
        if event.as_object().is_none() {
            continue;
        }
        for rule in &prepared {
            let segs = match &rule.segments {
                Ok(segs) => segs,
                Err(e) => return Err(e.clone().into()),
            };
            if segs.is_empty() {
                continue;
            }
            if legacy_path_has_literal_dotted_member(event, rule, segs)? {
                continue;
            }
            let mut values = Vec::new();
            collect_leaf_values(event, segs, 0, &mut values);
            for value in &values {
                let Some(canonical) = modes::tokenizable_text(value, host) else {
                    continue;
                };
                let empty = match &canonical {
                    PyText::Utf8(s) => s.is_empty(),
                    PyText::CodePoints(c) => c.is_empty(),
                };
                if empty {
                    continue;
                }
                if !seen_set.insert((rule.spec.field_path.clone(), canonical.clone())) {
                    continue;
                }
                items.push(TokenTarget {
                    field_path: rule.spec.field_path.clone(),
                    original_value: canonical,
                });
            }
        }
    }
    Ok(items)
}

#[cfg(test)]
mod tests {
    use super::*;
    use drc_core::json;

    fn ev(src: &str) -> Value {
        json::parse(src).unwrap()
    }

    fn rule(path: &str, mode: &str) -> RuleSpec {
        RuleSpec {
            field_path: path.into(),
            mode: mode.into(),
            hmac_key: b"42:salt".to_vec(),
            rule_id: Some(142),
        }
    }

    fn run(event: &str, rules: &[RuleSpec]) -> (Value, BatchOutcome) {
        let mut events = vec![ev(event)];
        let mut host = HostTable::default();
        let out = protect_events(&mut events, rules, TokenContext::default(), &mut host).unwrap();
        (events.pop().unwrap(), out)
    }

    #[test]
    fn masks_quoted_and_nested_members() {
        let (e, o) = run(
            r#"{"user.email":"s","user":{"email":"u"},"keep":7}"#,
            &[rule("$['user.email']", "full_mask")],
        );
        assert_eq!(
            e,
            ev(r#"{"user.email":"********","user":{"email":"u"},"keep":7}"#)
        );
        assert_eq!(o.masked_field_applications, 1);
        let (e, o) = run(
            r#"{"user.email":"s","user":{"email":"u"}}"#,
            &[rule("$.user.email", "full_mask")],
        );
        assert_eq!(e, ev(r#"{"user.email":"s","user":{"email":"u"}}"#));
        assert_eq!(o.warnings[0].error_message, AMBIGUOUS_LEGACY_PATH);
    }

    #[test]
    fn wildcard_index_and_drop() {
        let (e, o) = run(
            r#"{"items":[{"t":"a"},{"t":"b"}],"arr":[1,2,3]}"#,
            &[
                rule("$.items[].t", "full_mask"),
                rule("$.arr[-1]", "drop_field"),
            ],
        );
        assert_eq!(
            e,
            ev(r#"{"items":[{"t":"********"},{"t":"********"}],"arr":[1,2]}"#)
        );
        assert_eq!(o.masked_field_applications, 3);
        // A trailing wildcard selects the items (BFS F-2818: they used to leave in clear).
        let (e, o) = run(r#"{"tags":["a","b"]}"#, &[rule("$.tags[]", "full_mask")]);
        assert_eq!(e, ev(r#"{"tags":["********","********"]}"#));
        assert_eq!(o.masked_field_applications, 2);
    }

    #[test]
    fn list_values_are_targets_of_a_trailing_wildcard() {
        let source = r#"{"tags":["ab",{"k":1}],"grid":[["cd"]],"one":["ef"]}"#;
        for path in ["$.tags[]", "$.tags[][]"] {
            let (out, outcome) = run(source, &[rule(path, "full_mask")]);
            assert_eq!(outcome.masked_field_applications, 2, "{path}");
            assert_eq!(out.get("one"), ev(source).get("one"));
            assert!(!json::dumps_compact(&out).unwrap().contains("ab"));
        }
        let (out, _) = run(source, &[rule("$.grid[][][][]", "full_mask")]);
        assert!(!json::dumps_compact(&out).unwrap().contains("cd"));
        let (out, _) = run(source, &[rule("$.one[]", "drop_field")]);
        assert_eq!(json::dumps_compact(out.get("one").unwrap()).unwrap(), "[]");
    }

    #[test]
    fn drop_preserves_key_order() {
        let (e, o) = run(r#"{"a":1,"b":2,"c":3}"#, &[rule("$.b", "drop_field")]);
        assert_eq!(o.masked_field_applications, 1);
        assert_eq!(json::dumps_compact(&e).unwrap(), r#"{"a":1,"c":3}"#);
    }

    #[test]
    fn failure_midway_keeps_partial_mutations() {
        let mut host = HostTable::new(vec![crate::host::HostScalar::Str(vec![0xD800])]);
        let opaque = Value::Opaque(std::sync::Arc::new(drc_core::Opaque {
            id: 0,
            type_name: "str".into(),
        }));
        let mut map = drc_core::new_map();
        map.insert(
            "items".into(),
            Value::array(vec![ev(r#"{"t":"ok"}"#), {
                let mut m = drc_core::new_map();
                m.insert("t".into(), opaque);
                Value::object(m)
            }]),
        );
        let mut events = vec![Value::object(map)];
        let out = protect_events(
            &mut events,
            &[rule("$.items[].t", "hash")],
            TokenContext::default(),
            &mut host,
        )
        .unwrap();
        assert_eq!(out.masked_field_applications, 0);
        assert!(
            out.warnings[0]
                .error_message
                .contains("surrogates not allowed")
        );
        let first = &events[0].get("items").unwrap().as_array().unwrap()[0];
        assert!(
            first
                .get("t")
                .unwrap()
                .as_str()
                .unwrap()
                .starts_with("sha256:")
        );
    }

    #[test]
    fn invalid_path_is_a_warning() {
        let (_, o) = run(r#"{"a":1}"#, &[rule("$[", "full_mask")]);
        assert_eq!(
            o.warnings[0].error_message,
            "Unclosed bracket in Protection field path"
        );
        let (_, o) = run(r#"{"a":1}"#, &[rule("$", "full_mask")]);
        assert_eq!(o.warnings[0].error_message, "empty field_path segments");
    }

    #[test]
    fn tokenization_targets_are_distinct_and_skip_ambiguous() {
        let host = HostTable::default();
        let events = vec![
            ev(r#"{"a.b":"first","n":5}"#),
            ev(r#"{"a.b":" first ","n":5.0}"#),
        ];
        let rules = vec![
            ("$['a.b']".to_owned(), "tokenization".to_owned(), true),
            ("$.n".to_owned(), "tokenization".to_owned(), true),
        ];
        let got = collect_tokenization_targets(&events, &rules, &host).unwrap();
        let vals: Vec<_> = got
            .iter()
            .map(|t| (t.field_path.as_str(), t.original_value.clone()))
            .collect();
        assert_eq!(
            vals,
            vec![
                ("$['a.b']", PyText::Utf8("first".into())),
                ("$.n", PyText::Utf8("5".into())),
                ("$.n", PyText::Utf8("5.0".into())),
            ]
        );
        let amb = vec![ev(r#"{"user.email":"x","user":{"email":"y"}}"#)];
        let rules = vec![("$.user.email".to_owned(), "tokenization".to_owned(), true)];
        assert!(
            collect_tokenization_targets(&amb, &rules, &host)
                .unwrap()
                .is_empty()
        );
    }
}
