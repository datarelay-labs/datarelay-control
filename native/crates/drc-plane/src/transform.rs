//! Per-field advanced transforms (JSONata / regex extract) and the
//! full-event mapping modes (`full_event_jsonata`, `full_event_regex`).
//!
//! Results, codes and messages are identical to the former Python
//! implementation. Two failure modes are new because the engines are new:
//!
//! * a regex search that exceeds the backtracking budget of `drc-regex`
//!   reports `REGEX_EVALUATION_LIMIT` (Python could hang instead);
//! * pattern and JSONata error texts come from the Rust engines.

use std::cell::RefCell;
use std::collections::HashMap;
use std::rc::Rc;

use drc_core::json::{self, DumpOptions, OpaqueEncoder};
use drc_core::{Map, Opaque, Value, new_map, pystr};
use drc_jsonata::{Expression, JsonataError};
use drc_regex::{Flags, PyRegex, RegexError};

use crate::enrich::pyobj::{self, first_text, py_int, py_str};
use crate::enrich::{Host, RResult, Raise, RaiseKind};
use crate::error::ErrorKind;
use crate::mapping::BasicMapping;
use crate::paths;

pub const FULL_EVENT_JSONATA: &str = "full_event_jsonata";
pub const FULL_EVENT_REGEX: &str = "full_event_regex";

/// Outcome of one per-field advanced transform rule
/// (`FieldTransformRuleResult` on the Python side, same field order).
#[derive(Debug, Clone, PartialEq)]
pub struct FieldTransformResult {
    pub output_field: String,
    pub mode: String,
    pub rule_id: Option<String>,
    pub success: bool,
    pub value: Value,
    pub recovered_via_default: bool,
    pub warning_message: Option<String>,
    pub error_code: Option<String>,
    pub error_message: Option<String>,
    pub executed: bool,
    pub blocked: bool,
}

impl FieldTransformResult {
    fn ok(output_field: &str, mode: &str, rule_id: Option<String>, value: Value) -> Self {
        Self {
            output_field: output_field.to_owned(),
            mode: mode.to_owned(),
            rule_id,
            success: true,
            value,
            recovered_via_default: false,
            warning_message: None,
            error_code: None,
            error_message: None,
            executed: true,
            blocked: false,
        }
    }

    fn recovered(
        output_field: &str,
        mode: &str,
        rule_id: Option<String>,
        value: Value,
        warning: String,
    ) -> Self {
        Self {
            recovered_via_default: true,
            warning_message: Some(warning),
            ..Self::ok(output_field, mode, rule_id, value)
        }
    }

    pub(crate) fn error(
        output_field: &str,
        mode: &str,
        rule_id: Option<String>,
        code: &str,
        message: String,
    ) -> Self {
        Self {
            success: false,
            error_code: Some(code.to_owned()),
            error_message: Some(message),
            ..Self::ok(output_field, mode, rule_id, Value::Null)
        }
    }
}

/// Why `pattern` does not compile as a regex, or `None` when it does.
#[must_use]
pub fn regex_compile_error(pattern: &str) -> Option<String> {
    PyRegex::compile(pattern, Flags::default())
        .err()
        .map(|e| e.to_string())
}

/// Why `expression` does not compile as JSONata, or `None` when it does.
#[must_use]
pub fn jsonata_compile_error(expression: &str) -> Option<String> {
    Expression::compile(expression)
        .err()
        .map(|e| format!("{}: {}", e.code, e.message))
}

/// Compiled regex and JSONata expressions, shared by every event of a batch.
#[derive(Default)]
pub struct Engines {
    regexes: RefCell<HashMap<String, Result<Rc<PyRegex>, String>>>,
    jsonata: RefCell<HashMap<String, Result<Rc<Expression>, JsonataError>>>,
}

impl Engines {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// `re.compile(pattern)`; the error is the pattern error text.
    pub fn regex(&self, pattern: &str) -> Result<Rc<PyRegex>, String> {
        if let Some(hit) = self.regexes.borrow().get(pattern) {
            return hit.clone();
        }
        let compiled = PyRegex::compile(pattern, Flags::default())
            .map(Rc::new)
            .map_err(|e| e.to_string());
        self.regexes
            .borrow_mut()
            .insert(pattern.to_owned(), compiled.clone());
        compiled
    }

    /// The compiled JSONata expression.
    pub fn jsonata(&self, source: &str) -> Result<Rc<Expression>, JsonataError> {
        if let Some(hit) = self.jsonata.borrow().get(source) {
            return hit.clone();
        }
        let compiled = Expression::compile(source).map(Rc::new);
        self.jsonata
            .borrow_mut()
            .insert(source.to_owned(), compiled.clone());
        compiled
    }

    /// Compile and evaluate; `Ok(None)` is JSONata undefined.
    pub fn evaluate_jsonata(
        &self,
        source: &str,
        input: &Value,
    ) -> Result<Option<Value>, JsonataError> {
        self.jsonata(source)?.evaluate(input)
    }
}

/// Encodes host scalar subclasses (`IntEnum`, `str` subclasses) as their base
/// scalar, like `json.dumps`; anything else is not serializable.
struct HostEncoder<'a> {
    host: &'a dyn Host,
}

impl OpaqueEncoder for HostEncoder<'_> {
    fn encode_opaque(&mut self, opaque: &Opaque, out: &mut Vec<u8>) -> Result<(), String> {
        match self.host.opaque_scalar(opaque) {
            Some(scalar) => {
                let text =
                    json::dumps(&scalar, &DumpOptions::compact_unicode(), self).map_err(|e| e.0)?;
                out.extend_from_slice(text.as_bytes());
                Ok(())
            }
            None => Err(format!(
                "Object of type {} is not JSON serializable",
                opaque.type_name
            )),
        }
    }
}

/// `json.dumps(value, separators=(",", ":"), ensure_ascii=False)`.
pub fn dumps_compact_host(value: &Value, host: &dyn Host) -> RResult<String> {
    json::dumps(
        value,
        &DumpOptions::compact_unicode(),
        &mut HostEncoder { host },
    )
    .map_err(|e| {
        if e.0.contains("recursion") {
            Raise::recursion()
        } else {
            Raise::type_error(e.0)
        }
    })
}

/// `_coerce_regex_source`: the text a regex rule searches, `None` when missing.
fn coerce_regex_source(value: Option<&Value>, host: &dyn Host) -> RResult<Option<String>> {
    match value {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Str(s)) => Ok(Some(s.to_string())),
        Some(v @ (Value::Array(_) | Value::Object(_))) => dumps_compact_host(v, host).map(Some),
        Some(v) => match pyobj::as_text(v, host) {
            Some(text) => Ok(Some(text)),
            None => py_str(v, host).map(Some),
        },
    }
}

fn rule_map(rule: &Value) -> RResult<&Map> {
    rule.as_object().ok_or_else(|| {
        Raise::new(
            RaiseKind::Attribute,
            format!("'{}' object has no attribute 'get'", rule.type_name()),
        )
    })
}

/// `int(raw)` where `TypeError` / `ValueError` become `None`.
fn int_or_none(raw: &Value, host: &dyn Host) -> RResult<Option<i64>> {
    match py_int(raw, host) {
        Ok(i) => Ok(Some(pyobj::saturating_i64(&i))),
        Err(e) if matches!(e.kind, RaiseKind::Value | RaiseKind::Type) => Ok(None),
        Err(e) => Err(e),
    }
}

fn get_or(map: &Map, key: &str, fallback: Value) -> Value {
    map.get(key).cloned().unwrap_or(fallback)
}

/// Evaluate one persisted per-field JSONata / regex rule against `event`
/// (`event` must be an object).
pub fn evaluate_field_transform_rule(
    event: &Value,
    rule: &Value,
    engines: &Engines,
    host: &dyn Host,
) -> RResult<FieldTransformResult> {
    let rule = rule_map(rule)?;
    let mode = pyobj::lower(&first_text(rule, &["mode", "type"], host)?);
    let output_field = first_text(rule, &["output_field", "field", "target_field"], host)?;
    let rule_id = Some(first_text(rule, &["rule_id", "id"], host)?).filter(|s| !s.is_empty());
    let default = rule
        .get("default_value")
        .or_else(|| rule.get("fallback_value"))
        .cloned();

    if output_field.is_empty() {
        return Ok(FieldTransformResult::error(
            "",
            &mode,
            rule_id,
            "TRANSFORM_OUTPUT_FIELD_REQUIRED",
            "Advanced transform output field is required.".to_owned(),
        ));
    }
    let f = output_field.as_str();
    match mode.as_str() {
        "jsonata" => {
            let expression = first_text(rule, &["expression"], host)?;
            if expression.is_empty() {
                return Ok(FieldTransformResult::error(
                    f,
                    &mode,
                    rule_id,
                    "JSONATA_EXPRESSION_REQUIRED",
                    format!("{f}: JSONata expression is required."),
                ));
            }
            let value = match engines.evaluate_jsonata(&expression, event) {
                Ok(v) => v,
                Err(err) => {
                    return Ok(FieldTransformResult::error(
                        f,
                        &mode,
                        rule_id,
                        "JSONATA_EVALUATION_FAILED",
                        format!("{f}: JSONata evaluation failed: {err}"),
                    ));
                }
            };
            let value = value.unwrap_or(Value::Null);
            if value.is_null() {
                if let Some(default) = default {
                    return Ok(FieldTransformResult::recovered(
                        f,
                        &mode,
                        rule_id,
                        default,
                        format!("{f}: JSONata produced null/missing output; used default."),
                    ));
                }
            }
            Ok(FieldTransformResult::ok(f, &mode, rule_id, value))
        }
        "regex_extract" => {
            let source_path = first_text(rule, &["source_path", "path"], host)?;
            let pattern = first_text(rule, &["pattern"], host)?;
            if source_path.is_empty() || pattern.is_empty() {
                return Ok(FieldTransformResult::error(
                    f,
                    &mode,
                    rule_id,
                    "REGEX_RULE_INVALID",
                    format!("{f}: source_path and pattern are required."),
                ));
            }
            let group_raw = match rule.get("group") {
                Some(v) => v.clone(),
                None => get_or(rule, "capture_group", Value::Int(1)),
            };
            let group = int_or_none(&group_raw, host)?.unwrap_or(-1);
            if group < 1 {
                return Ok(FieldTransformResult::error(
                    f,
                    &mode,
                    rule_id,
                    "REGEX_GROUP_INVALID",
                    format!("{f}: capture group must be a positive integer."),
                ));
            }
            let raw = paths::extract_one(event, Some(&source_path), None)?;
            let Some(source) = coerce_regex_source(raw.as_ref(), host)? else {
                if let Some(default) = default {
                    return Ok(FieldTransformResult::recovered(
                        f,
                        &mode,
                        rule_id,
                        default,
                        format!("{f}: regex source missing; used default."),
                    ));
                }
                return Ok(FieldTransformResult::error(
                    f,
                    &mode,
                    rule_id,
                    "REGEX_SOURCE_MISSING",
                    format!("{f}: source at {source_path} is missing."),
                ));
            };
            let regex = match engines.regex(&pattern) {
                Ok(r) => r,
                Err(err) => {
                    return Ok(FieldTransformResult::error(
                        f,
                        &mode,
                        rule_id,
                        "REGEX_PATTERN_INVALID",
                        format!("{f}: invalid regex pattern ({err})."),
                    ));
                }
            };
            match regex.search(&source) {
                Ok(Some(m)) => {
                    // `group` is at least 1 here.
                    let index = usize::try_from(group).unwrap_or(usize::MAX);
                    if index <= m.group_count() {
                        if let Some(captured) = m.group(index) {
                            return Ok(FieldTransformResult::ok(
                                f,
                                &mode,
                                rule_id,
                                Value::str(captured),
                            ));
                        }
                    }
                }
                Ok(None) => {}
                Err(RegexError::Limit) => {
                    return Ok(FieldTransformResult::error(
                        f,
                        &mode,
                        rule_id,
                        "REGEX_EVALUATION_LIMIT",
                        format!("{f}: regex evaluation exceeded the backtracking limit."),
                    ));
                }
                Err(RegexError::Invalid(err)) => {
                    return Ok(FieldTransformResult::error(
                        f,
                        &mode,
                        rule_id,
                        "REGEX_PATTERN_INVALID",
                        format!("{f}: invalid regex pattern ({err})."),
                    ));
                }
            }
            if let Some(default) = default {
                return Ok(FieldTransformResult::recovered(
                    f,
                    &mode,
                    rule_id,
                    default,
                    format!("{f}: regex did not match; used default."),
                ));
            }
            Ok(FieldTransformResult::error(
                f,
                &mode,
                rule_id,
                "REGEX_NO_MATCH",
                format!("{f}: regex pattern did not match."),
            ))
        }
        _ => Ok(FieldTransformResult::error(
            f,
            &mode,
            rule_id,
            "TRANSFORM_MODE_UNSUPPORTED",
            format!(
                "{f}: unsupported advanced transform mode {}.",
                pystr::repr(&mode)
            ),
        )),
    }
}

/// Apply ordered per-field transforms; each rule sees the event plus the
/// outputs written so far.
pub fn apply_field_transform_rules(
    event: &Value,
    rules: &[Value],
    initial_output: Option<&Value>,
    engines: &Engines,
    host: &dyn Host,
) -> RResult<(Value, Vec<FieldTransformResult>)> {
    let output = match initial_output {
        Some(v @ Value::Object(_)) => v.clone(),
        _ => Value::object(new_map()),
    };
    let mut context = event.clone();
    if let (Some(ctx), Some(out)) = (context.object_mut(), output.as_object()) {
        for (k, v) in out {
            ctx.insert(k.clone(), v.clone());
        }
    }
    run_field_transform_rules(context, output, rules, engines, host)
}

/// The transform rules that follow a basic mapping: each rule sees the source
/// event plus the mapped output fields. What pass-through leaves of a partly
/// mapped source object does not replace that object, so an expression reads
/// the same input whatever happens to unmapped fields (BFS F-2731).
fn apply_rules_after_mapping(
    event: &Value,
    basic: &BasicMapping,
    mapped: Value,
    rules: &[Value],
    engines: &Engines,
    host: &dyn Host,
) -> RResult<(Value, Vec<FieldTransformResult>)> {
    let mut context = event.clone();
    if let (Some(ctx), Some(out)) = (context.object_mut(), mapped.as_object()) {
        for key in basic.output_fields() {
            if let Some(value) = out.get(key) {
                ctx.insert(key.clone(), value.clone());
            }
        }
    }
    run_field_transform_rules(context, mapped, rules, engines, host)
}

fn run_field_transform_rules(
    mut context: Value,
    mut output: Value,
    rules: &[Value],
    engines: &Engines,
    host: &dyn Host,
) -> RResult<(Value, Vec<FieldTransformResult>)> {
    let mut results = Vec::with_capacity(rules.len());
    for rule in rules {
        let result = evaluate_field_transform_rule(&context, rule, engines, host)?;
        if result.success && !result.output_field.is_empty() {
            let key: std::sync::Arc<str> = result.output_field.as_str().into();
            if let Some(out) = output.object_mut() {
                out.insert(key.clone(), result.value.clone());
            }
            if let Some(ctx) = context.object_mut() {
                ctx.insert(key, result.value.clone());
            }
        }
        results.push(result);
    }
    Ok((output, results))
}

/// Result of a full-event mapping: the mapped event, errors and warnings.
pub type FullEventOutcome = (Value, Vec<String>, Vec<String>);

/// `get_mapping_mode`: `str(field_mappings["mapping_mode"]).strip().lower()`.
pub fn mapping_mode(field_mappings: &Value, host: &dyn Host) -> RResult<Option<String>> {
    let Some(raw) = field_mappings
        .as_object()
        .and_then(|m| m.get("mapping_mode"))
    else {
        return Ok(None);
    };
    if raw.is_null() {
        return Ok(None);
    }
    let mode = pyobj::lower(pystr::strip(&py_str(raw, host)?));
    Ok(Some(mode).filter(|m| !m.is_empty()))
}

/// `full_event_regex` mapping.
pub fn apply_full_event_regex_mapping(
    event: &Value,
    field_mappings: &Map,
    engines: &Engines,
    host: &dyn Host,
) -> RResult<FullEventOutcome> {
    let preserve = matches!(
        field_mappings.get("preserve_source_fields"),
        Some(Value::Bool(true))
    );
    let mut base = if preserve {
        event.clone()
    } else {
        Value::object(new_map())
    };
    let mut errors = Vec::new();
    let mut warnings = Vec::new();
    let rules: Vec<&Map> = match field_mappings.get("regex_rules") {
        Some(Value::Array(items)) => items.iter().filter_map(Value::as_object).collect(),
        _ => Vec::new(),
    };
    if rules.is_empty() {
        errors.push(
            "Full-event regex mapping requires a non-empty \"regex_rules\" array.".to_owned(),
        );
        return Ok((base, errors, warnings));
    }
    for (index, rule) in rules.into_iter().enumerate() {
        let output_field = first_text(rule, &["output_field", "field"], host)?;
        let source_path = first_text(rule, &["source_path", "path"], host)?;
        let pattern = first_text(rule, &["pattern"], host)?;
        if output_field.is_empty() || source_path.is_empty() || pattern.is_empty() {
            errors.push(format!(
                "regex_rules[{index}]: output_field, source_path, and pattern are required"
            ));
            continue;
        }
        let group_raw = match rule.get("capture_group") {
            Some(v) => v.clone(),
            None => get_or(rule, "group", Value::Int(1)),
        };
        let Some(group) = int_or_none(&group_raw, host)? else {
            errors.push(format!("regex_rules[{index}]: group must be an integer"));
            continue;
        };
        if group < 0 {
            errors.push(format!("regex_rules[{index}]: group must be non-negative"));
            continue;
        }
        let default = match rule.get("default_value") {
            Some(v) => v.clone(),
            None => get_or(rule, "default", Value::Null),
        };
        let f = output_field.as_str();
        let key: std::sync::Arc<str> = f.into();
        let raw = paths::extract_one(event, Some(&source_path), None)?;
        let Some(source) = coerce_regex_source(raw.as_ref(), host)? else {
            if default.is_null() {
                errors.push(format!("{f}: source at {source_path} is missing"));
            } else {
                if let Some(m) = base.object_mut() {
                    m.insert(key, default);
                }
                warnings.push(format!("{f}: source missing; used default"));
            }
            continue;
        };
        let regex = match engines.regex(&pattern) {
            Ok(r) => r,
            Err(err) => {
                errors.push(format!("{f}: invalid pattern ({err})"));
                continue;
            }
        };
        let capture = if group > 0 {
            usize::try_from(group).unwrap_or(usize::MAX)
        } else {
            1
        };
        match regex.search(&source) {
            Ok(found) => {
                if let Some(m) = found {
                    if capture <= m.group_count() {
                        if let Some(captured) = m.group(capture) {
                            if let Some(o) = base.object_mut() {
                                o.insert(key, Value::str(captured));
                            }
                            continue;
                        }
                    }
                }
            }
            Err(RegexError::Limit) => {
                errors.push(format!(
                    "{f}: regex evaluation exceeded the backtracking limit"
                ));
                continue;
            }
            Err(RegexError::Invalid(err)) => {
                errors.push(format!("{f}: invalid pattern ({err})"));
                continue;
            }
        }
        if default.is_null() {
            errors.push(format!("{f}: pattern did not match"));
        } else {
            if let Some(o) = base.object_mut() {
                o.insert(key, default);
            }
            warnings.push(format!("{f}: no match; used default"));
        }
    }
    Ok((base, errors, warnings))
}

/// `full_event_jsonata` mapping.
pub fn apply_full_event_jsonata_mapping(
    event: &Value,
    field_mappings: &Map,
    engines: &Engines,
    host: &dyn Host,
) -> RResult<FullEventOutcome> {
    let empty = || Value::object(new_map());
    let expression = first_text(field_mappings, &["jsonata_expression"], host)?;
    if expression.is_empty() {
        return Ok((
            empty(),
            vec!["Full-event JSONata mapping requires a non-empty jsonata_expression.".to_owned()],
            Vec::new(),
        ));
    }
    match engines.evaluate_jsonata(&expression, event) {
        Err(err) => Ok((empty(), vec![format!("JSONata evaluation failed: {err}")], Vec::new())),
        Ok(Some(result @ Value::Object(_))) => Ok((result, Vec::new(), Vec::new())),
        Ok(_) => Ok((
            empty(),
            vec!["JSONata must return a JSON object (not a string, number, boolean, array, or null).".to_owned()],
            Vec::new(),
        )),
    }
}

/// `apply_full_event_mapping`: dispatch on the persisted mapping mode.
pub fn apply_full_event_mapping(
    event: &Value,
    field_mappings: &Value,
    engines: &Engines,
    host: &dyn Host,
) -> RResult<FullEventOutcome> {
    if event.as_object().is_none() {
        return Err(Raise::mapping(format!(
            "apply_full_event_mapping expects dict event, got {}",
            event.type_name()
        )));
    }
    let mode = mapping_mode(field_mappings, host)?;
    let fm = field_mappings.as_object();
    match (mode.as_deref(), fm) {
        (Some(FULL_EVENT_JSONATA), Some(fm)) => {
            apply_full_event_jsonata_mapping(event, fm, engines, host)
        }
        (Some(FULL_EVENT_REGEX), Some(fm)) => {
            apply_full_event_regex_mapping(event, fm, engines, host)
        }
        _ => Err(Raise::mapping(format!(
            "Unsupported full-event mapping mode: {}",
            mode.as_deref()
                .map_or_else(|| "None".to_owned(), pystr::repr)
        ))),
    }
}

/// A per-field mapping failure as stored in delivery logs.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MapFieldError {
    pub rule_id: Option<String>,
    pub output_field: String,
    pub error_code: String,
    pub error_message: String,
}

/// Per-event outcome of a mapping batch.
#[derive(Debug, Clone, PartialEq)]
pub struct MapOutcome {
    pub mapped: Value,
    /// `(error_code, error_message)` when the whole event failed.
    pub event_error: Option<(String, String)>,
    pub field_errors: Vec<MapFieldError>,
}

impl MapOutcome {
    fn failed(code: &str, message: String) -> Self {
        Self {
            mapped: Value::object(new_map()),
            event_error: Some((code.to_owned(), message)),
            field_errors: Vec::new(),
        }
    }
}

fn invalid_event_message(event: &Value) -> String {
    format!(
        "apply_mapping expects dict event, got {}",
        event.type_name()
    )
}

fn transform_field_errors(results: &[FieldTransformResult]) -> Vec<MapFieldError> {
    results
        .iter()
        .filter(|r| !r.success)
        .map(|r| MapFieldError {
            rule_id: r.rule_id.clone(),
            output_field: r.output_field.clone(),
            error_code: r
                .error_code
                .clone()
                .unwrap_or_else(|| "ADVANCED_TRANSFORM_FAILED".to_owned()),
            error_message: r
                .error_message
                .clone()
                .unwrap_or_else(|| "Advanced transform failed".to_owned()),
        })
        .collect()
}

/// Basic JSONPath mapping followed by the per-field transform rules.
pub fn map_event_with_transforms(
    event: &Value,
    basic: &BasicMapping,
    rules: &[Value],
    engines: &Engines,
    host: &dyn Host,
) -> RResult<(Value, Vec<FieldTransformResult>)> {
    let mapped = basic.apply(event)?;
    if rules.is_empty() {
        return Ok((mapped, Vec::new()));
    }
    apply_rules_after_mapping(event, basic, mapped, rules, engines, host)
}

/// Batch mapping with per-event structured errors (basic + transform rules).
pub fn map_batch_with_results(
    events: &[Value],
    basic: &BasicMapping,
    rules: &[Value],
    engines: &Engines,
    host: &dyn Host,
) -> RResult<Vec<MapOutcome>> {
    // Every basic projection runs before the first transform, as before.
    let mut mapped = Vec::with_capacity(events.len());
    for event in events {
        mapped.push(if event.as_object().is_some() {
            Some(basic.apply(event)?)
        } else {
            None
        });
    }
    let mut out = Vec::with_capacity(events.len());
    for (event, mapped) in events.iter().zip(mapped) {
        let Some(mapped) = mapped else {
            out.push(MapOutcome::failed(
                "MAPPING_EVENT_INVALID",
                invalid_event_message(event),
            ));
            continue;
        };
        if rules.is_empty() {
            out.push(MapOutcome {
                mapped,
                event_error: None,
                field_errors: Vec::new(),
            });
            continue;
        }
        let (mapped, results) =
            apply_rules_after_mapping(event, basic, mapped, rules, engines, host)?;
        out.push(MapOutcome {
            mapped,
            event_error: None,
            field_errors: transform_field_errors(&results),
        });
    }
    Ok(out)
}

/// Batch full-event mapping with per-event structured errors.
pub fn map_batch_full_with_results(
    events: &[Value],
    field_mappings: &Value,
    engines: &Engines,
    host: &dyn Host,
) -> RResult<Vec<MapOutcome>> {
    let mut out = Vec::with_capacity(events.len());
    for event in events {
        if event.as_object().is_none() {
            out.push(MapOutcome::failed(
                "MAPPING_EVENT_INVALID",
                invalid_event_message(event),
            ));
            continue;
        }
        match apply_full_event_mapping(event, field_mappings, engines, host) {
            Ok((mapped, errors, warnings)) => {
                if let Some(first) = errors.into_iter().next() {
                    out.push(MapOutcome::failed("MAPPING_FAILED", first));
                    continue;
                }
                let field_errors = warnings
                    .into_iter()
                    .map(|w| MapFieldError {
                        rule_id: None,
                        output_field: String::new(),
                        error_code: "MAPPING_FIELD_WARNING".to_owned(),
                        error_message: w,
                    })
                    .collect();
                out.push(MapOutcome {
                    mapped,
                    event_error: None,
                    field_errors,
                });
            }
            Err(err) if err.kind == RaiseKind::Plane(ErrorKind::Mapping) => {
                out.push(MapOutcome::failed("MAPPING_FAILED", err.message));
            }
            Err(err) => return Err(err),
        }
    }
    Ok(out)
}

/// `apply_mapping` over a batch of full-event mappings: the first failure raises.
pub fn map_batch_full_strict(
    events: &[Value],
    field_mappings: &Value,
    engines: &Engines,
    host: &dyn Host,
) -> RResult<Vec<Value>> {
    let mut out = Vec::with_capacity(events.len());
    for event in events {
        if event.as_object().is_none() {
            return Err(Raise::mapping(invalid_event_message(event)));
        }
        let (mapped, errors, _) = apply_full_event_mapping(event, field_mappings, engines, host)?;
        if let Some(first) = errors.into_iter().next() {
            return Err(Raise::mapping(first));
        }
        out.push(mapped);
    }
    Ok(out)
}

/// The `apply_mapping` error for the first failed transform, if any.
#[must_use]
pub fn first_transform_failure(results: &[FieldTransformResult]) -> Option<String> {
    results.iter().find(|r| !r.success).map(|r| {
        r.error_message
            .clone()
            .filter(|m| !m.is_empty())
            .or_else(|| r.error_code.clone().filter(|c| !c.is_empty()))
            .unwrap_or_else(|| "Advanced transform failed".to_owned())
    })
}

/// `apply_mapping` over a batch of basic + transform mappings: the first
/// failure raises.
pub fn map_batch_transform_strict(
    events: &[Value],
    basic: &BasicMapping,
    rules: &[Value],
    engines: &Engines,
    host: &dyn Host,
) -> RResult<Vec<Value>> {
    let mut out = Vec::with_capacity(events.len());
    for event in events {
        if event.as_object().is_none() {
            return Err(Raise::mapping(invalid_event_message(event)));
        }
        let (mapped, results) = map_event_with_transforms(event, basic, rules, engines, host)?;
        if let Some(message) = first_transform_failure(&results) {
            return Err(Raise::mapping(message));
        }
        out.push(mapped);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::enrich::PlainHost;

    fn v(text: &str) -> Value {
        json::parse(text).unwrap()
    }

    fn eval(event: &str, rule: &str) -> FieldTransformResult {
        evaluate_field_transform_rule(&v(event), &v(rule), &Engines::new(), &PlainHost).unwrap()
    }

    #[test]
    fn regex_extract_rules() {
        let ev = r#"{"msg": "user=alice id=42", "list": ["a", "é"], "n": 12345678901234567890}"#;
        let r = eval(
            ev,
            r#"{"mode": "regex_extract", "output_field": "u", "source_path": "$.msg", "pattern": "user=(\\w+)"}"#,
        );
        assert!(r.success);
        assert_eq!(r.value, Value::str("alice"));
        let r = eval(
            ev,
            r#"{"mode": "REGEX_EXTRACT ", "field": "x", "path": "$.list", "pattern": "\"(é)\"", "group": "1"}"#,
        );
        assert_eq!(r.value, Value::str("é"));
        let r = eval(
            ev,
            r#"{"mode": "regex_extract", "field": "x", "path": "$.n", "pattern": "(\\d{20})"}"#,
        );
        assert_eq!(r.value, Value::str("12345678901234567890"));
        let r = eval(
            ev,
            r#"{"mode": "regex_extract", "field": "x", "path": "$.msg", "pattern": "(z)", "default_value": null}"#,
        );
        assert!(r.recovered_via_default);
        assert_eq!(
            r.warning_message.as_deref(),
            Some("x: regex did not match; used default.")
        );
        let r = eval(
            ev,
            r#"{"mode": "regex_extract", "field": "x", "path": "$.missing", "pattern": "(z)"}"#,
        );
        assert_eq!(r.error_code.as_deref(), Some("REGEX_SOURCE_MISSING"));
        assert_eq!(
            r.error_message.as_deref(),
            Some("x: source at $.missing is missing.")
        );
        let r = eval(
            ev,
            r#"{"mode": "regex_extract", "field": "x", "path": "$.msg", "pattern": "(a)", "group": 2}"#,
        );
        assert_eq!(r.error_code.as_deref(), Some("REGEX_NO_MATCH"));
        let r = eval(
            ev,
            r#"{"mode": "regex_extract", "field": "x", "path": "$.msg", "pattern": "(a)", "group": "x"}"#,
        );
        assert_eq!(r.error_code.as_deref(), Some("REGEX_GROUP_INVALID"));
        let r = eval(
            ev,
            r#"{"mode": "regex_extract", "field": "x", "path": "$.msg", "pattern": "(a"}"#,
        );
        assert_eq!(r.error_code.as_deref(), Some("REGEX_PATTERN_INVALID"));
        let r = eval(ev, r#"{"mode": "other", "field": "x"}"#);
        assert_eq!(
            r.error_message.as_deref(),
            Some("x: unsupported advanced transform mode 'other'.")
        );
        let r = eval(ev, r#"{"mode": "jsonata", "field": " "}"#);
        assert_eq!(
            r.error_code.as_deref(),
            Some("TRANSFORM_OUTPUT_FIELD_REQUIRED")
        );
        let r = eval(ev, r#"{"mode": "jsonata", "field": "x"}"#);
        assert_eq!(r.error_code.as_deref(), Some("JSONATA_EXPRESSION_REQUIRED"));
        let err = evaluate_field_transform_rule(
            &v(ev),
            &v(
                r#"{"mode": "regex_extract", "field": "x", "path": "$.msg", "pattern": "(a)", "group": 1e400}"#,
            ),
            &Engines::new(),
            &PlainHost,
        );
        assert_eq!(err.unwrap_err().kind, RaiseKind::Overflow);
    }

    #[test]
    fn transforms_chain_through_context() {
        let rules = [
            v(
                r#"{"mode": "regex_extract", "field": "user", "path": "$.msg", "pattern": "user=(\\w+)"}"#,
            ),
            v(
                r#"{"mode": "regex_extract", "field": "initial", "path": "$.user", "pattern": "^(.)"}"#,
            ),
        ];
        let (out, results) = apply_field_transform_rules(
            &v(r#"{"msg": "user=bob"}"#),
            &rules,
            Some(&v(r#"{"kept": 1}"#)),
            &Engines::new(),
            &PlainHost,
        )
        .unwrap();
        assert_eq!(out, v(r#"{"kept": 1, "user": "bob", "initial": "b"}"#));
        assert!(results.iter().all(|r| r.success));
    }

    #[test]
    fn expression_input_does_not_depend_on_the_unmapped_policy() {
        // BFS F-2731: `actor.name` is mapped, so pass-through leaves `actor` without it.
        let fields = [("actor_name".to_owned(), "$.actor.name".to_owned())];
        let rules = [v(
            r#"{"mode": "jsonata", "field": "actor_at", "expression": "actor.name & \"@\" & country & \"/\" & actor_name"}"#,
        )];
        let event = v(r#"{"actor": {"name": "Bob", "id": 7}, "country": "KR"}"#);
        for pass_through in [false, true] {
            let basic = BasicMapping::compile(&fields, pass_through).unwrap();
            let engines = Engines::new();
            let (out, _) =
                map_event_with_transforms(&event, &basic, &rules, &engines, &PlainHost).unwrap();
            assert_eq!(
                out.as_object().unwrap().get("actor_at"),
                Some(&v(r#""Bob@KR/Bob""#)),
                "pass_through={pass_through}"
            );
            let batch = map_batch_with_results(
                std::slice::from_ref(&event),
                &basic,
                &rules,
                &engines,
                &PlainHost,
            )
            .unwrap();
            assert_eq!(batch[0].mapped, out);
        }
    }

    #[test]
    fn full_event_regex() {
        let fm = v(
            r#"{"mapping_mode": " Full_Event_Regex ", "preserve_source_fields": true, "regex_rules": [
            {"output_field": "user", "source_path": "$.msg", "pattern": "user=(\\w+)"},
            {"output_field": "port", "source_path": "$.msg", "pattern": "port=(\\d+)", "default": "0"},
            {"output_field": "bad", "source_path": "$.msg", "pattern": "x", "group": -1},
            {"output_field": "", "source_path": "$.msg", "pattern": "x"},
            {"output_field": "zero", "source_path": "$.msg", "pattern": "(u)ser", "capture_group": 0}
        ]}"#,
        );
        let (mapped, errors, warnings) = apply_full_event_mapping(
            &v(r#"{"msg": "user=bob"}"#),
            &fm,
            &Engines::new(),
            &PlainHost,
        )
        .unwrap();
        assert_eq!(
            mapped,
            v(r#"{"msg": "user=bob", "user": "bob", "port": "0", "zero": "u"}"#)
        );
        assert_eq!(
            errors,
            [
                "regex_rules[2]: group must be non-negative",
                "regex_rules[3]: output_field, source_path, and pattern are required"
            ]
        );
        assert_eq!(warnings, ["port: no match; used default"]);
        let err = apply_full_event_mapping(
            &v("{}"),
            &v(r#"{"mapping_mode": "x"}"#),
            &Engines::new(),
            &PlainHost,
        );
        assert_eq!(
            err.unwrap_err().message,
            "Unsupported full-event mapping mode: 'x'"
        );
    }

    #[test]
    fn full_event_jsonata_reports_engine_errors() {
        let fm =
            v(r#"{"mapping_mode": "full_event_jsonata", "jsonata_expression": "{\"out\": a}"}"#);
        let (mapped, errors, _) =
            apply_full_event_mapping(&v(r#"{"a": 1}"#), &fm, &Engines::new(), &PlainHost).unwrap();
        assert_eq!(mapped, v(r#"{"out": 1}"#));
        assert!(errors.is_empty());
        let fm = v(
            r#"{"mapping_mode": "full_event_jsonata", "jsonata_expression": "$error(\"boom\")"}"#,
        );
        let (mapped, errors, _) =
            apply_full_event_mapping(&v("{}"), &fm, &Engines::new(), &PlainHost).unwrap();
        assert_eq!(mapped, v("{}"));
        assert!(errors[0].starts_with("JSONata evaluation failed: "));
        let fm = v(r#"{"mapping_mode": "full_event_jsonata", "jsonata_expression": "  "}"#);
        let (_, errors, _) =
            apply_full_event_mapping(&v("{}"), &fm, &Engines::new(), &PlainHost).unwrap();
        assert_eq!(
            errors,
            ["Full-event JSONata mapping requires a non-empty jsonata_expression."]
        );
    }

    #[test]
    fn batch_outcomes() {
        let basic = BasicMapping::compile(&[("u".to_owned(), "$.user".to_owned())], false).unwrap();
        let rules = [v(
            r#"{"mode": "regex_extract", "field": "x", "path": "$.user", "pattern": "(q)"}"#,
        )];
        let events = [v(r#"{"user": "bob"}"#), v("[1]")];
        let out =
            map_batch_with_results(&events, &basic, &rules, &Engines::new(), &PlainHost).unwrap();
        assert_eq!(out[0].mapped, v(r#"{"u": "bob"}"#));
        assert_eq!(out[0].field_errors[0].error_code, "REGEX_NO_MATCH");
        assert_eq!(
            out[1].event_error,
            Some((
                "MAPPING_EVENT_INVALID".to_owned(),
                "apply_mapping expects dict event, got list".to_owned()
            ))
        );
        let err = map_batch_transform_strict(&events, &basic, &rules, &Engines::new(), &PlainHost)
            .unwrap_err();
        assert_eq!(err.message, "x: regex pattern did not match.");
    }
}
