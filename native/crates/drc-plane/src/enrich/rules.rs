//! The enrichment stage: static fields first, then the advanced rules
//! (calculated, lookup, conditional, normalize, jsonata, regex_extract) in
//! their persisted order, under one override policy.
//!
//! Warnings, field errors, codes and messages are identical to the former
//! Python rule executor; logging and timing stay in the control plane.

use std::collections::HashSet;
use std::sync::Arc;

use drc_core::{Map, Value, pystr};

use super::expression::{self, Fail};
use super::fields::{
    get_field_value, has_field_value, is_valid_field_path, resolve_field, set_field_value,
};
use super::pyobj::{
    self, as_scalar, as_text, first_text, first_truthy, py_eq_snapshot, py_repr, py_str, truthy,
};
use super::safety::sanitize_delivery_event;
use super::{Host, RResult, Raise, RaiseKind, datetime, lookup};
use crate::error::ErrorKind;
use crate::transform::{Engines, FieldTransformResult, evaluate_field_transform_rule};

pub const KEEP_EXISTING: &str = "KEEP_EXISTING";
pub const OVERRIDE: &str = "OVERRIDE";
pub const ERROR_ON_CONFLICT: &str = "ERROR_ON_CONFLICT";

const RESERVED_KEYS: [&str; 3] = ["__rules", "__computed", "advanced_fields"];
const RULE_TYPES: [&str; 7] = [
    "static",
    "calculated",
    "lookup",
    "conditional",
    "normalize",
    "jsonata",
    "regex_extract",
];

/// A rule-level problem that does not stop the stage.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Warning {
    pub code: String,
    pub message: String,
    pub rule_type: Option<String>,
    pub target_field: Option<String>,
}

impl Warning {
    fn new(code: &str, message: impl Into<String>, rule_type: &str, target_field: &str) -> Self {
        Self {
            code: code.to_owned(),
            message: message.into(),
            rule_type: Some(rule_type.to_owned()),
            target_field: Some(target_field.to_owned()),
        }
    }
}

/// A failed advanced transform, recorded in delivery logs.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FieldError {
    pub rule_id: Option<String>,
    pub output_field: String,
    pub error_code: String,
    pub error_message: String,
}

/// Result of enriching one event.
#[derive(Debug, Clone, PartialEq)]
pub struct ExecResult {
    pub event: Value,
    pub warnings: Vec<Warning>,
    pub field_errors: Vec<FieldError>,
    pub transform_results: Vec<FieldTransformResult>,
}

/// Result of enriching a batch: warnings are deduplicated.
#[derive(Debug, Clone, PartialEq)]
pub struct BatchResult {
    pub events: Vec<Value>,
    pub warnings: Vec<Warning>,
    pub field_errors: Vec<FieldError>,
}

/// One step of an enrichment trace.
#[derive(Debug, Clone, PartialEq)]
pub struct TraceStep {
    pub step_index: usize,
    pub rule_type: String,
    pub target_field: String,
    pub executed: bool,
    pub blocked: bool,
    pub before_present: bool,
    pub before_value: Value,
    pub after_present: bool,
    pub after_value: Value,
    pub changed: bool,
    pub warnings: Vec<Warning>,
    pub error_message: Option<String>,
}

impl TraceStep {
    fn skipped(step_index: usize, rule_type: &str, target_field: &str) -> Self {
        Self {
            step_index,
            rule_type: rule_type.to_owned(),
            target_field: target_field.to_owned(),
            executed: false,
            blocked: true,
            before_present: false,
            before_value: Value::Null,
            after_present: false,
            after_value: Value::Null,
            changed: false,
            warnings: Vec::new(),
            error_message: None,
        }
    }
}

/// Result of a trace: the sanitized event and one entry per planned step.
#[derive(Debug, Clone, PartialEq)]
pub struct TraceResult {
    pub event: Value,
    pub steps: Vec<TraceStep>,
}

fn map_of(event: &Value) -> &Map {
    event
        .as_object()
        .unwrap_or_else(|| unreachable!("enrichment events are objects"))
}

fn map_of_mut(event: &mut Value) -> &mut Map {
    event
        .object_mut()
        .unwrap_or_else(|| unreachable!("enrichment events are objects"))
}

/// `_validate_policy`: the policy name, or the `EnrichmentError` /
/// `TypeError` Python raised.
pub fn validate_policy(policy: &Value, host: &dyn Host) -> RResult<&'static str> {
    if matches!(policy, Value::Array(_) | Value::Object(_)) {
        return Err(Raise::type_error(format!(
            "unhashable type: '{}'",
            policy.type_name()
        )));
    }
    if let Some(text) = as_text(policy, host) {
        for known in [KEEP_EXISTING, OVERRIDE, ERROR_ON_CONFLICT] {
            if text == known {
                return Ok(known);
            }
        }
    }
    Err(Raise::enrichment(format!(
        "Unknown override_policy {}; expected one of ['ERROR_ON_CONFLICT', 'KEEP_EXISTING', 'OVERRIDE']",
        py_repr(policy, host)?
    )))
}

fn is_json_like(value: &Value, host: &dyn Host) -> bool {
    match value {
        Value::Object(map) => map.values().all(|v| is_json_like(v, host)),
        Value::Array(items) => items.iter().all(|v| is_json_like(v, host)),
        Value::Opaque(o) => host.opaque_is_json_scalar(o),
        _ => true,
    }
}

fn resolve_static_template(value: &Value, host: &dyn Host) -> Value {
    if let Some(text) = as_text(value, host) {
        let normalized = pyobj::lower(&pystr::strip(&text).replace(' ', ""));
        if normalized == "{{now_utc}}" {
            return Value::str(datetime::now_utc_iso());
        }
    }
    value.clone()
}

fn enrichment_items(enrichment: &Value) -> RResult<&Map> {
    enrichment
        .as_object()
        .ok_or_else(|| Raise::no_items(enrichment))
}

fn split_static_fields(enrichment: &Map, host: &dyn Host) -> Vec<(Arc<str>, Value)> {
    enrichment
        .iter()
        .filter(|(key, value)| {
            !RESERVED_KEYS.contains(&key.as_ref())
                && !value.as_object().is_some_and(|m| m.contains_key("type"))
        })
        .map(|(key, value)| (key.clone(), resolve_static_template(value, host)))
        .collect()
}

fn normalize_rule(
    rule: &Map,
    default_target: Option<&str>,
    host: &dyn Host,
) -> RResult<Option<Value>> {
    let rule_type = pyobj::lower(&first_text(rule, &["type", "mode"], host)?);
    if !RULE_TYPES.contains(&rule_type.as_str()) {
        return Ok(None);
    }
    let fallback = Value::str(default_target.unwrap_or(""));
    let target_value = first_truthy(
        rule,
        &["target_field", "fieldName", "field_name"],
        fallback,
        host,
    )?;
    let target = pystr::strip(&py_str(&target_value, host)?).to_owned();
    if target.is_empty() {
        return Ok(None);
    }
    if matches!(rule.get("enabled"), Some(Value::Bool(false))) {
        return Ok(None);
    }
    let mut out = rule.clone();
    out.insert("type".into(), Value::str(rule_type));
    out.insert("target_field".into(), Value::str(target));
    Ok(Some(Value::object(out)))
}

fn iter_advanced_rules(enrichment: &Map, host: &dyn Host) -> RResult<Vec<Value>> {
    let mut rules = Vec::new();
    if let Some(Value::Object(raw_rules)) = enrichment.get("__rules") {
        for (key, value) in raw_rules.iter() {
            let key_type = pyobj::lower(pystr::strip(key));
            match value {
                Value::Object(rule) if rule.contains_key("type") => {
                    if let Some(normalized) = normalize_rule(rule, Some(key), host)? {
                        rules.push(normalized);
                    }
                }
                Value::Array(items) => {
                    for item in items.iter() {
                        let Some(item) = item.as_object() else {
                            continue;
                        };
                        let mut merged = item.clone();
                        if RULE_TYPES.contains(&key_type.as_str()) && !merged.contains_key("type") {
                            merged.insert("type".into(), Value::str(&key_type));
                        }
                        if let Some(normalized) = normalize_rule(&merged, None, host)? {
                            rules.push(normalized);
                        }
                    }
                }
                _ => {}
            }
        }
    }
    if let Some(Value::Object(raw_computed)) = enrichment.get("__computed") {
        for (key, value) in raw_computed.iter() {
            let Some(spec) = value.as_object() else {
                continue;
            };
            let Some(expr) = spec.get("expression") else {
                continue;
            };
            if as_text(expr, host).is_none() {
                continue;
            }
            let mut rule = Map::default();
            rule.insert("type".into(), Value::str("calculated"));
            rule.insert("target_field".into(), Value::Str(key.clone()));
            rule.insert("expression".into(), expr.clone());
            rule.insert("enabled".into(), Value::Bool(true));
            rules.push(Value::object(rule));
        }
    }
    if let Some(Value::Array(raw_advanced)) = enrichment.get("advanced_fields") {
        for item in raw_advanced.iter() {
            let Some(item) = item.as_object() else {
                continue;
            };
            let mut merged = item.clone();
            let mode = pyobj::lower(&first_text(&merged, &["mode"], host)?);
            if mode != "jsonata" && mode != "regex_extract" {
                continue;
            }
            merged.insert("type".into(), Value::str(&mode));
            let target = first_text(&merged, &["target_field", "output_field", "field"], host)?;
            merged.insert("target_field".into(), Value::str(target));
            if let Some(normalized) = normalize_rule(&merged, None, host)? {
                rules.push(normalized);
            }
        }
    }
    Ok(rules)
}

fn should_apply(target: &str, event: &Map, policy: &str) -> RResult<bool> {
    if policy == OVERRIDE {
        return Ok(true);
    }
    if has_field_value(event, target) {
        if policy == ERROR_ON_CONFLICT {
            return Err(Raise::enrichment(format!(
                "Enrichment field {} conflicts with existing event field (override_policy={policy})",
                pystr::repr(target)
            )));
        }
        return Ok(false);
    }
    Ok(true)
}

fn apply_static_fields(
    event: &mut Value,
    fields: &[(Arc<str>, Value)],
    policy: &str,
    host: &dyn Host,
) -> RResult<()> {
    for (key, value) in fields {
        let target = pystr::strip(key);
        if target.is_empty() {
            continue;
        }
        if !is_json_like(value, host) {
            return Err(Raise::enrichment(format!(
                "Enrichment value for field {} must be JSON-like; got {}",
                pystr::repr(key),
                value.type_name()
            )));
        }
        if !should_apply(target, map_of(event), policy)? || !is_valid_field_path(target) {
            continue;
        }
        let map = map_of_mut(event);
        if target.contains('.') {
            set_field_value(map, target, value.clone());
        } else {
            map.insert(Arc::from(target), value.clone());
        }
    }
    Ok(())
}

/// `(keyword, field, operand)` of the `exists X` / `X contains Y` forms.
fn parse_condition(when: &str) -> Option<(&'static str, String, String)> {
    let text = pystr::strip(when);
    if text.is_empty() {
        return None;
    }
    let lower = pyobj::lower(text);
    if lower.starts_with("exists ") {
        let rest: String = text.chars().skip(7).collect();
        return Some(("exists", pystr::strip(&rest).to_owned(), String::new()));
    }
    if lower.contains(" contains ") {
        let (field, operand) = text.split_once(" contains ").unwrap_or((text, ""));
        let operand = pystr::strip(operand).trim_matches(['\'', '"']);
        return Some((
            "contains",
            pystr::strip(field).to_owned(),
            operand.to_owned(),
        ));
    }
    None
}

fn condition_error(when: &str) -> RResult<Option<String>> {
    if parse_condition(when).is_some() {
        return Ok(None);
    }
    expression::expression_syntax_error(when)
}

fn evaluate_condition(when: &str, event: &Map, host: &dyn Host) -> RResult<bool> {
    let Some((op, field, operand)) = parse_condition(when) else {
        return match expression::evaluate_condition_expression(when, event, host) {
            Ok(b) => Ok(b),
            Err(Fail::Expr(_)) => Ok(false),
            Err(Fail::Raise(err)) => Err(err),
        };
    };
    let value = resolve_field(event, &field);
    if op == "exists" {
        return Ok(!value.is_null() && !py_str(&value, host)?.is_empty());
    }
    let text = if truthy(&value, host)? {
        py_str(&value, host)?
    } else {
        String::new()
    };
    Ok(text.contains(&operand))
}

fn apply_calculated(
    event: &mut Value,
    rule: &Map,
    policy: &str,
    warnings: &mut Vec<Warning>,
    host: &dyn Host,
) -> RResult<()> {
    let target = py_str(rule.get("target_field").unwrap_or(&Value::Null), host)?;
    let expression = py_str(
        &first_truthy(rule, &["expression"], Value::str(""), host)?,
        host,
    )?;
    if !should_apply(&target, map_of(event), policy)? {
        return Ok(());
    }
    let value = match expression::evaluate_calculated_expression(&expression, map_of(event), host) {
        Ok(v) => v,
        Err(Fail::Expr(message)) => {
            warnings.push(Warning::new(
                "calculated_expression_failed",
                message,
                "calculated",
                &target,
            ));
            return Ok(());
        }
        Err(Fail::Raise(err)) => return Err(err),
    };
    if !set_field_value(map_of_mut(event), &target, value) {
        warnings.push(Warning::new(
            "invalid_field_path",
            format!("Could not write calculated field {}", pystr::repr(&target)),
            "calculated",
            &target,
        ));
    }
    Ok(())
}

fn apply_lookup(
    event: &mut Value,
    rule: &Map,
    policy: &str,
    warnings: &mut Vec<Warning>,
    host: &dyn Host,
) -> RResult<()> {
    let target = py_str(rule.get("target_field").unwrap_or(&Value::Null), host)?;
    let table = py_str(
        &first_truthy(rule, &["lookup_table", "lookupTable"], Value::str(""), host)?,
        host,
    )?;
    let key_field = first_text(
        rule,
        &["key_field", "lookup_key_field", "lookupKeyField"],
        host,
    )?;
    if table.is_empty() || key_field.is_empty() {
        warnings.push(Warning::new(
            "invalid_rule_definition",
            "Lookup rule requires lookup_table and key_field",
            "lookup",
            &target,
        ));
        return Ok(());
    }
    if !should_apply(&target, map_of(event), policy)? {
        return Ok(());
    }
    let raw_key = resolve_field(map_of(event), &key_field);
    let key_text = if raw_key.is_null() {
        None
    } else {
        Some(py_str(&raw_key, host)?)
    };
    let Some(key_text) = key_text.filter(|k| !pystr::is_blank(k)) else {
        warnings.push(Warning::new(
            "lookup_key_missing",
            format!(
                "Lookup key field {} is missing on event",
                pystr::repr(&key_field)
            ),
            "lookup",
            &target,
        ));
        return Ok(());
    };
    match lookup::lookup_value(&table, &key_text) {
        Some(resolved) => {
            set_field_value(map_of_mut(event), &target, Value::str(resolved));
        }
        None => warnings.push(Warning::new(
            "lookup_miss",
            format!(
                "No lookup value for key {} in table {}",
                py_repr(&raw_key, host)?,
                pystr::repr(&table)
            ),
            "lookup",
            &target,
        )),
    }
    Ok(())
}

fn apply_conditional(
    event: &mut Value,
    rule: &Map,
    policy: &str,
    warnings: &mut Vec<Warning>,
    host: &dyn Host,
) -> RResult<()> {
    let target = py_str(rule.get("target_field").unwrap_or(&Value::Null), host)?;
    if !should_apply(&target, map_of(event), policy)? {
        return Ok(());
    }
    let Some(Value::Array(conditions)) = rule.get("conditions") else {
        warnings.push(Warning::new(
            "conditional_invalid",
            "Conditional rule requires conditions list",
            "conditional",
            &target,
        ));
        return Ok(());
    };
    let mut value = first_truthy(
        rule,
        &["default", "conditionalDefault"],
        Value::str(""),
        host,
    )?;
    let mut matched = false;
    for item in conditions.iter() {
        let Some(item) = item.as_object() else {
            continue;
        };
        let when = py_str(&first_truthy(item, &["when"], Value::str(""), host)?, host)?;
        if !when.is_empty() && evaluate_condition(&when, map_of(event), host)? {
            value = item.get("then").cloned().unwrap_or_else(|| Value::str(""));
            matched = true;
            break;
        }
        if pystr::is_blank(&when) {
            continue;
        }
        if let Some(err) = condition_error(&when)? {
            warnings.push(Warning::new(
                "conditional_invalid",
                format!(
                    "Unrecognized condition syntax: {} ({err})",
                    pystr::repr(&when)
                ),
                "conditional",
                &target,
            ));
        }
    }
    if !matched && pystr::is_blank(&py_str(&value, host)?) {
        warnings.push(Warning::new(
            "conditional_invalid",
            "No condition matched and default is empty",
            "conditional",
            &target,
        ));
    }
    set_field_value(map_of_mut(event), &target, value);
    Ok(())
}

/// `_normalize_value`.
pub fn normalize_value(raw: &Value, fmt: &str, host: &dyn Host) -> RResult<Value> {
    let text = if raw.is_null() {
        String::new()
    } else {
        py_str(raw, host)?
    };
    match pyobj::lower(pystr::strip(fmt)).as_str() {
        "lowercase" => Ok(Value::str(pyobj::lower(&text))),
        "uppercase" => Ok(Value::str(pyobj::upper(&text))),
        "trim" => Ok(Value::str(pystr::strip(&text))),
        "iso8601" | "iso_8601" => {
            let iso = match as_scalar(raw, host) {
                Value::Bool(_) | Value::Int(_) | Value::BigInt(_) | Value::Float(_) => {
                    let ts = pyobj::py_float_of_number(raw, host)?.unwrap_or_default();
                    datetime::normalize_timestamp(ts)?
                }
                _ => datetime::normalize_iso_text(&text, host)?,
            };
            Ok(Value::str(iso))
        }
        _ => Err(Raise::value(format!(
            "Unsupported normalize format {}",
            pystr::repr(fmt)
        ))),
    }
}

fn apply_normalize(
    event: &mut Value,
    rule: &Map,
    policy: &str,
    warnings: &mut Vec<Warning>,
    host: &dyn Host,
) -> RResult<()> {
    let target = py_str(rule.get("target_field").unwrap_or(&Value::Null), host)?;
    let source = first_text(
        rule,
        &["source_field", "normalizeSourceField", "sourceField"],
        host,
    )?;
    let fmt = py_str(
        &first_truthy(
            rule,
            &["format", "normalizeFormat"],
            Value::str("iso8601"),
            host,
        )?,
        host,
    )?;
    if source.is_empty() {
        warnings.push(Warning::new(
            "invalid_rule_definition",
            "Normalize rule requires source_field",
            "normalize",
            &target,
        ));
        return Ok(());
    }
    if !should_apply(&target, map_of(event), policy)? {
        return Ok(());
    }
    let raw = resolve_field(map_of(event), &source);
    let value = match normalize_value(&raw, &fmt, host) {
        Ok(v) => v,
        Err(err) if matches!(err.kind, RaiseKind::Value | RaiseKind::Type) => {
            warnings.push(Warning::new(
                "normalize_failed",
                err.message,
                "normalize",
                &target,
            ));
            return Ok(());
        }
        Err(err) => return Err(err),
    };
    set_field_value(map_of_mut(event), &target, value);
    Ok(())
}

struct Sinks<'a> {
    warnings: &'a mut Vec<Warning>,
    field_errors: &'a mut Vec<FieldError>,
    transform_results: &'a mut Vec<FieldTransformResult>,
}

#[allow(clippy::too_many_lines)]
fn apply_advanced_transform(
    event: &mut Value,
    rule_value: &Value,
    rule_type: &str,
    policy: &str,
    sinks: &mut Sinks<'_>,
    engines: &Engines,
    host: &dyn Host,
) -> RResult<()> {
    let rule = map_of(rule_value);
    let rule_id = Some(first_text(rule, &["rule_id", "id"], host)?).filter(|s| !s.is_empty());
    let target = first_text(rule, &["target_field", "output_field", "field"], host)?;
    if target.is_empty() {
        let failure = FieldTransformResult {
            output_field: String::new(),
            mode: rule_type.to_owned(),
            rule_id: rule_id.clone(),
            success: false,
            value: Value::Null,
            recovered_via_default: false,
            warning_message: None,
            error_code: Some("TRANSFORM_OUTPUT_FIELD_REQUIRED".to_owned()),
            error_message: Some("Advanced transform output field is required.".to_owned()),
            executed: true,
            blocked: false,
        };
        sinks.transform_results.push(failure);
        sinks.field_errors.push(FieldError {
            rule_id,
            output_field: String::new(),
            error_code: "TRANSFORM_OUTPUT_FIELD_REQUIRED".to_owned(),
            error_message: "Advanced transform output field is required.".to_owned(),
        });
        return Ok(());
    }
    if !should_apply(&target, map_of(event), policy)? {
        let existing = if has_field_value(map_of(event), &target) {
            get_field_value(map_of(event), &target)
        } else {
            Value::Null
        };
        sinks.transform_results.push(FieldTransformResult {
            output_field: target.clone(),
            mode: rule_type.to_owned(),
            rule_id,
            success: true,
            value: existing,
            recovered_via_default: false,
            warning_message: Some(format!("{target}: existing value kept by override policy.")),
            error_code: None,
            error_message: None,
            executed: false,
            blocked: true,
        });
        return Ok(());
    }
    let result = evaluate_field_transform_rule(event, rule_value, engines, host)?;
    if !result.success {
        sinks.field_errors.push(FieldError {
            rule_id: result.rule_id.clone(),
            output_field: result.output_field.clone(),
            error_code: result
                .error_code
                .clone()
                .filter(|c| !c.is_empty())
                .unwrap_or_else(|| "ADVANCED_TRANSFORM_FAILED".to_owned()),
            error_message: result
                .error_message
                .clone()
                .filter(|m| !m.is_empty())
                .unwrap_or_else(|| "Advanced transform failed".to_owned()),
        });
        sinks.transform_results.push(result);
        return Ok(());
    }
    if !set_field_value(map_of_mut(event), &target, result.value.clone()) {
        let message = format!(
            "Could not write advanced transform field {}",
            pystr::repr(&target)
        );
        sinks.field_errors.push(FieldError {
            rule_id: result.rule_id.clone(),
            output_field: target.clone(),
            error_code: "INVALID_FIELD_PATH".to_owned(),
            error_message: message.clone(),
        });
        sinks.transform_results.push(FieldTransformResult {
            output_field: target,
            success: false,
            error_code: Some("INVALID_FIELD_PATH".to_owned()),
            error_message: Some(message),
            executed: true,
            blocked: false,
            ..result
        });
        return Ok(());
    }
    if result.recovered_via_default {
        let message = result
            .warning_message
            .clone()
            .filter(|m| !m.is_empty())
            .unwrap_or_else(|| format!("{target}: used default value"));
        sinks.warnings.push(Warning::new(
            "transform_default_used",
            message,
            rule_type,
            &target,
        ));
    }
    sinks.transform_results.push(result);
    Ok(())
}

fn apply_advanced_rule(
    event: &mut Value,
    rule_value: &Value,
    policy: &str,
    sinks: &mut Sinks<'_>,
    engines: &Engines,
    host: &dyn Host,
) -> RResult<()> {
    let rule = map_of(rule_value);
    let rule_type = py_str(
        &first_truthy(rule, &["type", "mode"], Value::str(""), host)?,
        host,
    )?;
    match rule_type.as_str() {
        "calculated" => apply_calculated(event, rule, policy, sinks.warnings, host),
        "lookup" => apply_lookup(event, rule, policy, sinks.warnings, host),
        "conditional" => apply_conditional(event, rule, policy, sinks.warnings, host),
        "normalize" => apply_normalize(event, rule, policy, sinks.warnings, host),
        "jsonata" | "regex_extract" => {
            apply_advanced_transform(event, rule_value, &rule_type, policy, sinks, engines, host)
        }
        _ => {
            let target = py_str(
                &first_truthy(rule, &["target_field"], Value::str(""), host)?,
                host,
            )?;
            sinks.warnings.push(Warning::new(
                "invalid_rule_definition",
                format!("Unsupported rule type {}", pystr::repr(&rule_type)),
                &rule_type,
                &target,
            ));
            Ok(())
        }
    }
}

fn require_event(event: &Value) -> RResult<()> {
    if event.as_object().is_none() {
        return Err(Raise::enrichment(format!(
            "execute_enrichment expects dict event, got {}",
            event.type_name()
        )));
    }
    Ok(())
}

/// Apply static fields and advanced rules to one event.
pub fn execute_enrichment(
    event: &Value,
    enrichment: &Value,
    policy: &Value,
    engines: &Engines,
    host: &dyn Host,
) -> RResult<ExecResult> {
    let policy = validate_policy(policy, host)?;
    require_event(event)?;
    let mut result = ExecResult {
        event: Value::Null,
        warnings: Vec::new(),
        field_errors: Vec::new(),
        transform_results: Vec::new(),
    };
    if !truthy(enrichment, host)? {
        result.event = sanitize_delivery_event(event);
        return Ok(result);
    }
    let items = enrichment_items(enrichment)?;
    let static_fields = split_static_fields(items, host);
    let advanced = iter_advanced_rules(items, host)?;
    let mut current = event.clone();
    apply_static_fields(&mut current, &static_fields, policy, host)?;
    let mut sinks = Sinks {
        warnings: &mut result.warnings,
        field_errors: &mut result.field_errors,
        transform_results: &mut result.transform_results,
    };
    for rule in &advanced {
        apply_advanced_rule(&mut current, rule, policy, &mut sinks, engines, host)?;
    }
    result.event = sanitize_delivery_event(&current);
    Ok(result)
}

/// Enrich a batch; warnings are deduplicated by `(code, target_field, message)`.
pub fn execute_enrichments_batch(
    events: &[Value],
    enrichment: &Value,
    policy: &Value,
    engines: &Engines,
    host: &dyn Host,
) -> RResult<BatchResult> {
    let mut batch = BatchResult {
        events: Vec::with_capacity(events.len()),
        warnings: Vec::new(),
        field_errors: Vec::new(),
    };
    let mut seen: HashSet<(String, Option<String>, String)> = HashSet::new();
    for event in events {
        let result = execute_enrichment(event, enrichment, policy, engines, host)?;
        batch.events.push(result.event);
        for w in result.warnings {
            if seen.insert((w.code.clone(), w.target_field.clone(), w.message.clone())) {
                batch.warnings.push(w);
            }
        }
        batch.field_errors.extend(result.field_errors);
    }
    Ok(batch)
}

fn trace_value(event: &Value, target: &str) -> (bool, Value) {
    let map = map_of(event);
    let present = has_field_value(map, target);
    (
        present,
        if present {
            get_field_value(map, target)
        } else {
            Value::Null
        },
    )
}

enum PlanStep {
    Static(Arc<str>, Value),
    Rule(Value),
}

/// Trace the enrichment step by step without changing its semantics.
pub fn execute_enrichment_trace(
    event: &Value,
    enrichment: &Value,
    policy: &Value,
    through_step: Option<i64>,
    engines: &Engines,
    host: &dyn Host,
) -> RResult<TraceResult> {
    let policy = validate_policy(policy, host)?;
    require_event(event)?;
    let items = enrichment_items(enrichment)?;
    let mut plan: Vec<(String, String, PlanStep)> = Vec::new();
    for (key, value) in split_static_fields(items, host) {
        plan.push((
            "static".to_owned(),
            key.to_string(),
            PlanStep::Static(key, value),
        ));
    }
    for rule in iter_advanced_rules(items, host)? {
        let map = map_of(&rule);
        let rule_type = py_str(&first_truthy(map, &["type"], Value::str(""), host)?, host)?;
        let target = py_str(
            &first_truthy(map, &["target_field"], Value::str(""), host)?,
            host,
        )?;
        plan.push((rule_type, target, PlanStep::Rule(rule)));
    }

    let mut current = event.clone();
    let mut steps = Vec::with_capacity(plan.len());
    let mut failed = false;
    for (step_index, (rule_type, target_field, payload)) in plan.into_iter().enumerate() {
        if through_step.is_some_and(|limit| i64::try_from(step_index).unwrap_or(i64::MAX) > limit) {
            break;
        }
        if failed {
            steps.push(TraceStep::skipped(step_index, &rule_type, &target_field));
            continue;
        }
        let (before_present, before_value) = trace_value(&current, &target_field);
        let mut warnings = Vec::new();
        let mut field_errors = Vec::new();
        let mut transform_results = Vec::new();
        let mut error_message = None;
        let outcome = match &payload {
            PlanStep::Static(key, value) => {
                apply_static_fields(&mut current, &[(key.clone(), value.clone())], policy, host)
            }
            PlanStep::Rule(rule) => {
                let mut sinks = Sinks {
                    warnings: &mut warnings,
                    field_errors: &mut field_errors,
                    transform_results: &mut transform_results,
                };
                apply_advanced_rule(&mut current, rule, policy, &mut sinks, engines, host)
            }
        };
        match outcome {
            Ok(()) => {}
            Err(err) if err.kind == RaiseKind::Plane(ErrorKind::Enrichment) => {
                error_message = Some(err.message);
                failed = true;
            }
            Err(err) => return Err(err),
        }
        if error_message.is_none() {
            if let Some(first) = field_errors.first() {
                error_message = Some(first.error_message.clone());
                failed = true;
            }
        }
        let (after_present, after_value) = trace_value(&current, &target_field);
        let same_value = py_eq_snapshot(&before_value, &after_value, host)?;
        let (executed, blocked) = match transform_results.last() {
            Some(result) => (result.executed, result.blocked),
            None => {
                let inferred = policy == KEEP_EXISTING
                    && before_present
                    && error_message.is_none()
                    && field_errors.is_empty()
                    && warnings.is_empty()
                    && before_present == after_present
                    && same_value;
                (!inferred, inferred)
            }
        };
        steps.push(TraceStep {
            step_index,
            rule_type,
            target_field,
            executed,
            blocked,
            before_present,
            before_value,
            after_present,
            after_value,
            changed: before_present != after_present || !same_value,
            warnings,
            error_message,
        });
    }
    Ok(TraceResult {
        event: sanitize_delivery_event(&current),
        steps,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::enrich::PlainHost;
    use drc_core::json;

    fn v(text: &str) -> Value {
        json::parse(text).unwrap()
    }

    fn run(event: &str, enrichment: &str, policy: &str) -> RResult<ExecResult> {
        execute_enrichment(
            &v(event),
            &v(enrichment),
            &Value::str(policy),
            &Engines::new(),
            &PlainHost,
        )
    }

    #[test]
    fn static_and_calculated() {
        let out = run(
            r#"{"a": 2, "b": 3, "__secret": 1, "keep": "x"}"#,
            r#"{" vendor ": "acme", "keep": "y", "meta.src": "api", "__rules": {"sum": {"type": "calculated", "expression": "a + b"}},
                "__computed": {"prod": {"expression": "a * b"}}}"#,
            KEEP_EXISTING,
        )
        .unwrap();
        assert_eq!(
            out.event,
            v(
                r#"{"a": 2, "b": 3, "keep": "x", "vendor": "acme", "meta": {"src": "api"}, "sum": 5, "prod": 6}"#
            )
        );
        assert!(out.warnings.is_empty());
        let err = run(r#"{"keep": 1}"#, r#"{"keep": 2}"#, ERROR_ON_CONFLICT).unwrap_err();
        assert_eq!(
            err.message,
            "Enrichment field 'keep' conflicts with existing event field (override_policy=ERROR_ON_CONFLICT)"
        );
        let err = run("{}", "{}", "nope").unwrap_err();
        assert_eq!(
            err.message,
            "Unknown override_policy 'nope'; expected one of ['ERROR_ON_CONFLICT', 'KEEP_EXISTING', 'OVERRIDE']"
        );
        let err = run("{}", "[1]", OVERRIDE).unwrap_err();
        assert_eq!(err.message, "'list' object has no attribute 'items'");
        assert_eq!(run(r#"{"__x": 1}"#, "[]", OVERRIDE).unwrap().event, v("{}"));
    }

    #[test]
    fn lookup_conditional_normalize() {
        let enrichment = r#"{"__rules": {
            "lookup": [{"target_field": "region_name", "lookup_table": "aws_regions", "key_field": "region"},
                       {"target_field": "miss", "lookup_table": "aws_regions", "key_field": "nokey"}],
            "conditional": [{"target_field": "tier", "conditions": [
                {"when": "score >= 90", "then": "gold"}, {"when": "score >", "then": "x"}], "default": "std"}],
            "normalize": [{"target_field": "ts", "source_field": "when"},
                          {"target_field": "up", "source_field": "region", "format": "uppercase"},
                          {"target_field": "bad", "source_field": "region"}]}}"#;
        let out = run(
            r#"{"region": "us-east-1", "score": 50, "when": "2024-01-02T03:04:05Z"}"#,
            enrichment,
            KEEP_EXISTING,
        )
        .unwrap();
        let ev = out.event.as_object().unwrap();
        assert_eq!(ev["region_name"], Value::str("US East (N. Virginia)"));
        assert_eq!(ev["tier"], Value::str("std"));
        assert_eq!(ev["ts"], Value::str("2024-01-02T03:04:05Z"));
        assert_eq!(ev["up"], Value::str("US-EAST-1"));
        let codes: Vec<_> = out
            .warnings
            .iter()
            .map(|w| (w.code.as_str(), w.message.as_str()))
            .collect();
        assert_eq!(
            codes,
            [
                (
                    "lookup_key_missing",
                    "Lookup key field 'nokey' is missing on event"
                ),
                (
                    "conditional_invalid",
                    "Unrecognized condition syntax: 'score >' (Malformed expression: unexpected end)"
                ),
                ("normalize_failed", "Invalid isoformat string: 'us-east-1'"),
            ]
        );
    }

    #[test]
    fn contains_and_exists_conditions() {
        let ev = v(r#"{"msg": "Hello World", "z": 0}"#);
        let ev = ev.as_object().unwrap();
        assert!(evaluate_condition("msg contains 'World'", ev, &PlainHost).unwrap());
        assert!(!evaluate_condition("msg contains world", ev, &PlainHost).unwrap());
        assert!(evaluate_condition("msg CONTAINS nothing", ev, &PlainHost).unwrap());
        assert!(evaluate_condition("exists msg", ev, &PlainHost).unwrap());
        assert!(evaluate_condition("exists z", ev, &PlainHost).unwrap());
        assert!(!evaluate_condition("exists nope", ev, &PlainHost).unwrap());
    }

    #[test]
    fn advanced_fields_and_trace() {
        let enrichment = v(r#"{"tag": "t", "advanced_fields": [
            {"mode": "regex_extract", "output_field": "user", "source_path": "$.msg", "pattern": "u=(\\w+)"},
            {"mode": "regex_extract", "output_field": "port", "source_path": "$.msg", "pattern": "p=(\\d+)", "default_value": "0"},
            {"mode": "regex_extract", "output_field": "gone", "source_path": "$.nope", "pattern": "x"},
            {"mode": "regex_extract", "output_field": "after", "source_path": "$.msg", "pattern": "(u)"}]}"#);
        let event = v(r#"{"msg": "u=bob", "tag": "old"}"#);
        let out = execute_enrichment(
            &event,
            &enrichment,
            &Value::str(KEEP_EXISTING),
            &Engines::new(),
            &PlainHost,
        )
        .unwrap();
        assert_eq!(
            out.event,
            v(r#"{"msg": "u=bob", "tag": "old", "user": "bob", "port": "0", "after": "u"}"#)
        );
        assert_eq!(out.field_errors[0].error_code, "REGEX_SOURCE_MISSING");
        assert_eq!(out.warnings[0].code, "transform_default_used");

        let trace = execute_enrichment_trace(
            &event,
            &enrichment,
            &Value::str(KEEP_EXISTING),
            None,
            &Engines::new(),
            &PlainHost,
        )
        .unwrap();
        let summary: Vec<_> = trace
            .steps
            .iter()
            .map(|s| (s.rule_type.as_str(), s.executed, s.blocked, s.changed))
            .collect();
        assert_eq!(
            summary,
            [
                ("static", false, true, false),
                ("regex_extract", true, false, true),
                ("regex_extract", true, false, true),
                ("regex_extract", true, false, false),
                ("regex_extract", false, true, false),
            ]
        );
        assert_eq!(
            trace.steps[3].error_message.as_deref(),
            Some("gone: source at $.nope is missing.")
        );
        let partial = execute_enrichment_trace(
            &event,
            &enrichment,
            &Value::str(OVERRIDE),
            Some(0),
            &Engines::new(),
            &PlainHost,
        )
        .unwrap();
        assert_eq!(partial.steps.len(), 1);
        assert!(partial.steps[0].changed);
    }

    #[test]
    fn batch_dedupes_warnings() {
        let events = [v(r#"{"a": 1}"#), v(r#"{"a": 2}"#)];
        let enrichment = v(r#"{"__rules": {"x": {"type": "calculated", "expression": "a +"}}}"#);
        let out = execute_enrichments_batch(
            &events,
            &enrichment,
            &Value::str(OVERRIDE),
            &Engines::new(),
            &PlainHost,
        )
        .unwrap();
        assert_eq!(out.events.len(), 2);
        assert_eq!(out.warnings.len(), 1);
    }
}
