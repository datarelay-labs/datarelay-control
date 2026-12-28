//! Python surface of sensitive detection, field protection and AI policy payload checks.
//!
//! Every function crosses the boundary once for its whole input. The control
//! plane resolves rules, derives key material, talks to the identity vault and
//! persists findings; the data plane reads and rewrites the payloads.

use std::collections::HashSet;

use drc_core::Value;
use drc_protect::detect::{Detector, Hit, Limits};
use drc_protect::engine::{self, RuleSpec};
use drc_protect::modes::{self, TokenContext, TokenMap};
use drc_protect::path::{self, Seg};
use drc_protect::policy::{self, AiCondition};
use drc_protect::rules::{self, FieldNameRules, RuleHit};
use drc_protect::trace::{Space, TraceBatch, trace_fields as trace_fields_in};
use drc_protect::{HostScalar, HostTable, PyText, text};
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};

use crate::convert::Boundary;

fn code_points_of(obj: &Bound<'_, PyAny>) -> PyResult<Vec<u32>> {
    let raw = obj.call_method1("encode", ("utf-32-le", "surrogatepass"))?;
    let bytes = raw.cast::<PyBytes>()?.as_bytes();
    Ok(bytes
        .chunks_exact(4)
        .map(|c| u32::from_le_bytes([c[0], c[1], c[2], c[3]]))
        .collect())
}

/// Python `str` (any instance) as [`PyText`].
fn py_text(obj: &Bound<'_, PyAny>) -> PyResult<PyText> {
    let s = obj
        .cast::<PyString>()
        .map_err(|_| PyTypeError::new_err("expected a str"))?;
    match s.to_str() {
        Ok(text) => Ok(PyText::Utf8(text.to_owned())),
        Err(_) => Ok(PyText::CodePoints(code_points_of(obj)?)),
    }
}

fn py_text_object<'py>(py: Python<'py>, value: &PyText) -> PyResult<Bound<'py, PyAny>> {
    match value {
        PyText::Utf8(s) => Ok(PyString::new(py, s).into_any()),
        PyText::CodePoints(cps) => {
            let bytes: Vec<u8> = cps.iter().flat_map(|c| c.to_le_bytes()).collect();
            PyBytes::new(py, &bytes).call_method1("decode", ("utf-32-le", "surrogatepass"))
        }
    }
}

/// Classify the opaque handles of one boundary crossing (`isinstance` semantics).
fn host_table(boundary: &Boundary, py: Python<'_>) -> PyResult<HostTable> {
    let mut kinds = Vec::with_capacity(boundary.opaque_objects().len());
    for obj in boundary.opaque_objects() {
        let obj = obj.bind(py);
        let kind = if obj.is_instance_of::<PyString>() {
            HostScalar::Str(code_points_of(obj)?)
        } else if obj.is_instance_of::<PyInt>() {
            HostScalar::Int(obj.str()?.to_str()?.to_owned())
        } else if obj.is_instance_of::<PyFloat>() {
            HostScalar::Float(obj.str()?.to_str()?.to_owned())
        } else {
            HostScalar::Other
        };
        kinds.push(kind);
    }
    Ok(HostTable::new(kinds))
}

/// Hand strings synthesized by masking (lone surrogates) back to the boundary.
fn register_synthesized(boundary: &mut Boundary, host: &HostTable, py: Python<'_>) -> PyResult<()> {
    for (offset, scalar) in host.synthesized().iter().enumerate() {
        let HostScalar::Str(cps) = scalar else {
            continue;
        };
        let obj = py_text_object(py, &PyText::CodePoints(cps.clone()))?;
        let value = boundary.push_object(&obj)?;
        let expected = host.base() + offset;
        if !matches!(&value, Value::Opaque(o) if o.id as usize == expected) {
            return Err(PyTypeError::new_err("synthesized value handle mismatch"));
        }
    }
    Ok(())
}

fn engine_err(err: engine::EngineError) -> PyErr {
    PyValueError::new_err(err.0)
}

fn token_map_from(obj: Option<&Bound<'_, PyDict>>) -> PyResult<Option<TokenMap>> {
    let Some(dict) = obj else { return Ok(None) };
    let mut map = TokenMap::with_capacity(dict.len());
    for (key, token) in dict.iter() {
        let Ok((path, value)) = key.extract::<(Bound<'_, PyAny>, Bound<'_, PyAny>)>() else {
            continue;
        };
        let (Ok(path), Ok(value)) = (path.cast::<PyString>(), value.cast::<PyString>()) else {
            continue;
        };
        let Ok(path) = path.to_str() else {
            continue;
        };
        // Vault keys may hold lone surrogates (str values are tokenized as is).
        let value = match value.to_str() {
            Ok(v) => PyText::Utf8(v.to_owned()),
            Err(_) => PyText::from_code_points(code_points_of(value.as_any())?),
        };
        map.insert((path.to_owned(), value), token.str()?.to_str()?.to_owned());
    }
    Ok(Some(map))
}

/// `(events, masked_field_applications, warnings)` returned by [`protect_events`].
type ProtectOutcome<'py> = (
    Bound<'py, PyList>,
    usize,
    Vec<(String, Option<i64>, String)>,
);

/// Apply Protection rules to a batch of events.
///
/// `rules` are `(field_path, protection_mode, hmac_key, rule_id)` in application order.
/// Returns `(events, masked_field_applications, warnings)` where non-dict events are
/// passed through as the same objects and warnings are `(field_path, rule_id, message)`.
#[pyfunction]
#[pyo3(signature = (events, rules, token_map=None, has_db=false))]
pub fn protect_events<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
    rules: Vec<(String, String, Vec<u8>, Option<i64>)>,
    token_map: Option<&Bound<'py, PyDict>>,
    has_db: bool,
) -> PyResult<ProtectOutcome<'py>> {
    let mut boundary = Boundary::new();
    let mut items: Vec<Bound<'py, PyAny>> = Vec::new();
    let mut values = Vec::new();
    let mut is_event = Vec::new();
    for item in events.try_iter()? {
        let item = item?;
        let dict = item.is_instance_of::<PyDict>();
        if dict {
            values.push(boundary.to_value(&item)?);
        }
        is_event.push(dict);
        items.push(item);
    }
    let specs: Vec<RuleSpec> = rules
        .into_iter()
        .map(|(field_path, mode, hmac_key, rule_id)| RuleSpec {
            field_path,
            mode,
            hmac_key,
            rule_id,
        })
        .collect();
    let tokens = token_map_from(token_map)?;
    let mut host = host_table(&boundary, py)?;
    let ctx = TokenContext {
        token_map: tokens.as_ref(),
        has_db,
    };
    let outcome =
        engine::protect_events(&mut values, &specs, ctx, &mut host).map_err(engine_err)?;
    register_synthesized(&mut boundary, &host, py)?;
    let out = PyList::empty(py);
    let mut protected = values.iter();
    for (item, dict) in items.iter().zip(is_event) {
        if dict {
            let value = protected
                .next()
                .ok_or_else(|| PyTypeError::new_err("event count mismatch"))?;
            out.append(boundary.to_py(py, value)?)?;
        } else {
            out.append(item)?;
        }
    }
    let warnings = outcome
        .warnings
        .into_iter()
        .map(|w| (w.field_path, w.rule_id, w.error_message))
        .collect();
    Ok((out, outcome.masked_field_applications, warnings))
}

/// For every query, the output paths that carry its field after a Transform.
///
/// `queries` are `(space, path)`; `space` says which events the path names a field of:
/// `source`, `shared` (after the shared Transform) or `output`.
#[pyfunction]
pub fn trace_fields(
    py: Python<'_>,
    source: &Bound<'_, PyAny>,
    shared: &Bound<'_, PyAny>,
    output: &Bound<'_, PyAny>,
    queries: Vec<(String, String)>,
) -> PyResult<Vec<Vec<String>>> {
    let queries = queries
        .into_iter()
        .map(|(space, path)| {
            let space = match space.as_str() {
                "source" => Space::Source,
                "shared" => Space::Shared,
                "output" => Space::Output,
                other => return Err(PyTypeError::new_err(format!("unknown space {other:?}"))),
            };
            Ok((space, path))
        })
        .collect::<PyResult<Vec<_>>>()?;
    let mut boundary = Boundary::new();
    let source = batch_values(&mut boundary, source)?;
    let shared = batch_values(&mut boundary, shared)?;
    let output = batch_values(&mut boundary, output)?;
    let host = host_table(&boundary, py)?;
    let batch = TraceBatch {
        source: &source,
        shared: &shared,
        output: &output,
    };
    Ok(trace_fields_in(&batch, &queries, &host))
}

/// Distinct `{"field_path", "original_value"}` tokenization targets of a batch.
///
/// `rules` are `(field_path, protection_mode, enabled)`.
#[pyfunction]
pub fn collect_tokenization_targets<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
    rules: Vec<(String, String, bool)>,
) -> PyResult<Bound<'py, PyList>> {
    let mut boundary = Boundary::new();
    let mut values = Vec::new();
    for item in events.try_iter()? {
        let item = item?;
        if item.is_instance_of::<PyDict>() {
            values.push(boundary.to_value(&item)?);
        }
    }
    let host = host_table(&boundary, py)?;
    let targets =
        engine::collect_tokenization_targets(&values, &rules, &host).map_err(engine_err)?;
    let out = PyList::empty(py);
    for target in targets {
        let row = PyDict::new(py);
        row.set_item("field_path", target.field_path)?;
        row.set_item(
            "original_value",
            py_text_object(py, &target.original_value)?,
        )?;
        out.append(row)?;
    }
    Ok(out)
}

/// Decode a Protection field path into `str` member names, `"[]"` wildcards and `int` indexes.
#[pyfunction]
pub fn parse_protection_path<'py>(
    py: Python<'py>,
    field_path: &str,
) -> PyResult<Bound<'py, PyList>> {
    let segs = path::parse_protection_path(field_path).map_err(|e| PyValueError::new_err(e.0))?;
    let out = PyList::empty(py);
    for seg in segs {
        match seg {
            Seg::Key(k) => out.append(k)?,
            Seg::Wildcard => out.append("[]")?,
            Seg::Index(ix) => out.append(py.get_type::<PyInt>().call1((ix.text,))?)?,
        }
    }
    Ok(out)
}

fn single_value<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
    f: impl FnOnce(&Value, &mut HostTable) -> Result<Value, String>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let v = boundary.to_value(value)?;
    let mut host = host_table(&boundary, py)?;
    let out = f(&v, &mut host).map_err(PyValueError::new_err)?;
    register_synthesized(&mut boundary, &host, py)?;
    boundary.to_py(py, &out)
}

/// `full_mask` protection of one value.
#[pyfunction]
pub fn full_mask_value<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    single_value(py, value, |v, host| Ok(modes::full_mask(v, host)))
}

/// `partial_mask` protection of one value.
#[pyfunction]
pub fn partial_mask_value<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    single_value(py, value, |v, host| Ok(modes::partial_mask(v, host)))
}

/// `hash` protection of one value with the given HMAC key.
#[pyfunction]
pub fn hash_mask_value<'py>(
    py: Python<'py>,
    value: &Bound<'py, PyAny>,
    hmac_key: Vec<u8>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let v = boundary.to_value(value)?;
    let host = host_table(&boundary, py)?;
    match modes::hash_mask(&v, &hmac_key, &host) {
        Ok(out) => boundary.to_py(py, &out),
        // Same exception Python raised from `str.encode("utf-8")`.
        Err(_) => {
            value.call_method1("encode", ("utf-8",))?;
            Err(PyValueError::new_err("value cannot be encoded as UTF-8"))
        }
    }
}

fn limits(max_depth: i64, max_paths: usize, max_events: usize) -> Limits {
    Limits {
        max_depth,
        max_paths,
        max_events,
    }
}

fn rule_hit_dict<'py>(
    py: Python<'py>,
    hit: &RuleHit,
    prefix: Option<(&str, &str)>,
) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    if let Some((field_path, inferred_type)) = prefix {
        d.set_item("field_path", field_path)?;
        d.set_item("inferred_type", inferred_type)?;
    }
    d.set_item("sensitivity_class", hit.sensitivity_class)?;
    d.set_item("detection_method", hit.detection_method)?;
    d.set_item("matched_rule", &hit.matched_rule)?;
    d.set_item("matched_segment", &hit.matched_segment)?;
    if let Some(pattern) = hit.pattern {
        d.set_item("pattern", pattern)?;
    }
    Ok(d)
}

fn hits_list<'py>(py: Python<'py>, hits: &[Hit]) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for hit in hits {
        out.append(rule_hit_dict(
            py,
            &hit.rule,
            Some((&hit.field_path, hit.inferred_type)),
        )?)?;
    }
    Ok(out)
}

fn batch_values(boundary: &mut Boundary, events: &Bound<'_, PyAny>) -> PyResult<Vec<Value>> {
    events
        .try_iter()?
        .map(|item| boundary.to_value(&item?))
        .collect()
}

/// Sensitive-field detector configured with the control plane's secret field names.
#[pyclass(name = "SensitiveDetector", frozen, module = "datarelay_dataplane")]
pub struct PySensitiveDetector {
    inner: Detector,
}

#[pymethods]
impl PySensitiveDetector {
    #[new]
    fn new(sensitive_field_names: &Bound<'_, PyAny>) -> PyResult<Self> {
        let mut names = Vec::new();
        for name in sensitive_field_names.try_iter()? {
            names.push(name?.extract::<String>()?);
        }
        Ok(Self {
            inner: Detector {
                field_rules: FieldNameRules::new(names),
            },
        })
    }

    /// Detect sensitive fields in one batch; returns `(hits, paths_scanned)`.
    fn detect<'py>(
        &self,
        py: Python<'py>,
        events: &Bound<'py, PyAny>,
        max_depth: i64,
        max_paths: usize,
        max_events: usize,
    ) -> PyResult<(Bound<'py, PyList>, usize)> {
        let mut boundary = Boundary::new();
        let values = batch_values(&mut boundary, events)?;
        let host = host_table(&boundary, py)?;
        let (hits, scanned) =
            self.inner
                .detect(&values, limits(max_depth, max_paths, max_events), &host);
        Ok((hits_list(py, &hits)?, scanned))
    }

    /// Number of distinct field paths in the batch inventory.
    fn count_paths(
        &self,
        py: Python<'_>,
        events: &Bound<'_, PyAny>,
        max_depth: i64,
        max_paths: usize,
        max_events: usize,
    ) -> PyResult<usize> {
        let mut boundary = Boundary::new();
        let values = batch_values(&mut boundary, events)?;
        let host = host_table(&boundary, py)?;
        Ok(drc_protect::detect::count_paths(
            &values,
            limits(max_depth, max_paths, max_events),
            &host,
        ))
    }

    /// Field-name rule hits for one path.
    fn evaluate_field_name_rules<'py>(
        &self,
        py: Python<'py>,
        field_path: &str,
    ) -> PyResult<Bound<'py, PyList>> {
        let out = PyList::empty(py);
        for hit in self.inner.field_rules.evaluate(field_path) {
            out.append(rule_hit_dict(py, &hit, None)?)?;
        }
        Ok(out)
    }

    /// Findings for free text inspected as `prompt_text` / `response_text` plus embedded emails.
    fn findings_from_text<'py>(
        &self,
        py: Python<'py>,
        text_value: &Bound<'py, PyAny>,
        max_depth: i64,
        max_paths: usize,
        max_events: usize,
    ) -> PyResult<Bound<'py, PyList>> {
        let event = PyDict::new(py);
        event.set_item("prompt_text", text_value)?;
        event.set_item("response_text", text_value)?;
        let mut boundary = Boundary::new();
        let values = vec![boundary.to_value(event.as_any())?];
        let host = host_table(&boundary, py)?;
        let (hits, _) = self
            .inner
            .detect(&values, limits(max_depth, max_paths, max_events), &host);
        let out = hits_list(py, &hits)?;
        let cps = match py_text(text_value)? {
            PyText::Utf8(s) => text::code_points(&s),
            PyText::CodePoints(c) => c,
        };
        if rules::embedded_email_search(&cps) {
            let d = PyDict::new(py);
            d.set_item("field_path", "$.prompt_text")?;
            d.set_item("inferred_type", "string")?;
            d.set_item("sensitivity_class", rules::CLASS_PII)?;
            d.set_item("detection_method", rules::METHOD_PATTERN)?;
            d.set_item("matched_rule", "pattern.email")?;
            out.append(d)?;
        }
        Ok(out)
    }
}

fn text_cps(value: &Bound<'_, PyAny>) -> PyResult<Vec<u32>> {
    Ok(match py_text(value)? {
        PyText::Utf8(s) => text::code_points(&s),
        PyText::CodePoints(c) => c,
    })
}

/// Last field path component, normalized (`[]` stripped, lower case).
#[pyfunction]
pub fn leaf_segment(field_path: &str) -> String {
    rules::leaf_segment(field_path)
}

/// Value pattern hit (PEM, payment card, email) for one sampled path, or `None`.
#[pyfunction]
#[pyo3(signature = (field_path, *, inferred_type, sample_value))]
pub fn evaluate_pattern_rules<'py>(
    py: Python<'py>,
    field_path: &str,
    inferred_type: &str,
    sample_value: Option<&Bound<'py, PyAny>>,
) -> PyResult<Option<Bound<'py, PyDict>>> {
    let sample = sample_value
        .filter(|v| !v.is_none())
        .map(text_cps)
        .transpose()?;
    rules::evaluate_pattern_rules(field_path, inferred_type, sample.as_deref())
        .map(|hit| rule_hit_dict(py, &hit, None))
        .transpose()
}

/// `"-----BEGIN" in value and "-----END" in value`.
#[pyfunction]
pub fn pem_pattern_match(value: &Bound<'_, PyAny>) -> PyResult<bool> {
    Ok(rules::pem_pattern_match(&text_cps(value)?))
}

/// Whole-value email pattern (length-capped).
#[pyfunction]
pub fn email_pattern_match(value: &Bound<'_, PyAny>) -> PyResult<bool> {
    Ok(rules::email_pattern_match(&text_cps(value)?))
}

/// Evaluate AI policy payload conditions against one text.
///
/// `conditions` are `(inspection_type, pattern, ignore_case, keyword)`; returns one flag each.
#[pyfunction]
pub fn match_ai_policy_conditions(
    text_value: &Bound<'_, PyAny>,
    conditions: &Bound<'_, PyAny>,
    finding_classes: HashSet<String>,
) -> PyResult<Vec<bool>> {
    let subject = py_text(text_value)?;
    let mut parsed = Vec::new();
    for item in conditions.try_iter()? {
        let item = item?;
        let tuple = item.cast::<PyTuple>()?;
        let inspection: String = tuple.get_item(0)?.extract()?;
        let ignore_case: bool = tuple.get_item(2)?.extract()?;
        parsed.push(match inspection.as_str() {
            "regex" => AiCondition::Regex {
                pattern: tuple.get_item(1)?.extract::<String>().unwrap_or_default(),
                ignore_case,
            },
            "keyword" => AiCondition::Keyword {
                keyword: py_text(&tuple.get_item(3)?)?,
                ignore_case,
            },
            "pii" => AiCondition::Pii,
            "secret_pattern" => AiCondition::SecretPattern,
            "sensitive_content" => AiCondition::SensitiveContent,
            _ => AiCondition::Unknown,
        });
    }
    Ok(policy::ai_rule_matches(&subject, &parsed, &finding_classes))
}
