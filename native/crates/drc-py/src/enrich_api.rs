//! Python surface of the per-field transforms, full-event mapping modes,
//! calculated expressions and the enrichment stage.
//!
//! Each call crosses the boundary once for its whole input. Results come back
//! as plain tuples; the control plane wraps them in its dataclasses and does
//! the logging.

use std::cell::RefCell;

use drc_core::{Opaque, Value};
use drc_plane::PlaneError;
use drc_plane::enrich::expression::{self, Fail};
use drc_plane::enrich::rules::{self, FieldError, TraceStep, Warning};
use drc_plane::enrich::{Civil, Host, RResult, Raise, RaiseKind, fields, lookup, safety};
use drc_plane::transform::{self, Engines, FieldTransformResult, MapOutcome};
use pyo3::exceptions::{
    PyAttributeError, PyOSError, PyOverflowError, PyRecursionError, PyRuntimeError, PyTypeError,
    PyValueError,
};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyFloat, PyInt, PyList, PySet, PyString, PyTuple};

use crate::convert::Boundary;
use crate::errors::plane_err;
use crate::plane_api::PyBasicMapping;

/// [`Host`] backed by the Python objects of one call.
struct PyHost<'a, 'py> {
    py: Python<'py>,
    boundary: &'a Boundary,
    /// The Python exception behind the last [`RaiseKind::Host`] failure.
    stash: RefCell<Option<PyErr>>,
}

impl<'a, 'py> PyHost<'a, 'py> {
    fn new(py: Python<'py>, boundary: &'a Boundary) -> Self {
        Self {
            py,
            boundary,
            stash: RefCell::new(None),
        }
    }

    fn object(&self, opaque: &Opaque) -> RResult<Bound<'py, PyAny>> {
        self.boundary
            .opaque_object(self.py, opaque.id)
            .map_err(|e| self.fail(e))
    }

    fn fail(&self, err: PyErr) -> Raise {
        let message = err.to_string();
        *self.stash.borrow_mut() = Some(err);
        Raise::new(RaiseKind::Host, message)
    }

    fn to_py(&self, value: &Value) -> RResult<Bound<'py, PyAny>> {
        self.boundary
            .to_py(self.py, value)
            .map_err(|e| self.fail(e))
    }

    /// The Python exception for a data-plane failure.
    fn error(&self, err: Raise) -> PyErr {
        match err.kind {
            RaiseKind::Plane(kind) => plane_err(PlaneError {
                kind,
                message: err.message,
            }),
            RaiseKind::Value => PyValueError::new_err(err.message),
            RaiseKind::Type => PyTypeError::new_err(err.message),
            RaiseKind::Attribute => PyAttributeError::new_err(err.message),
            RaiseKind::Overflow => PyOverflowError::new_err(err.message),
            RaiseKind::Recursion => PyRecursionError::new_err(err.message),
            RaiseKind::Os(errno) => {
                let prefix = format!("[Errno {errno}] ");
                let text = err
                    .message
                    .strip_prefix(&prefix)
                    .unwrap_or(&err.message)
                    .to_owned();
                PyOSError::new_err((errno, text))
            }
            RaiseKind::Host => self
                .stash
                .borrow_mut()
                .take()
                .unwrap_or_else(|| PyRuntimeError::new_err(err.message)),
        }
    }
}

impl Host for PyHost<'_, '_> {
    fn opaque_str(&self, value: &Opaque) -> RResult<String> {
        let obj = self.object(value)?;
        let text = obj.str().map_err(|e| self.fail(e))?;
        Ok(text.to_string_lossy().into_owned())
    }

    fn opaque_repr(&self, value: &Opaque) -> RResult<String> {
        let obj = self.object(value)?;
        let text = obj.repr().map_err(|e| self.fail(e))?;
        Ok(text.to_string_lossy().into_owned())
    }

    fn opaque_truthy(&self, value: &Opaque) -> RResult<bool> {
        self.object(value)?.is_truthy().map_err(|e| self.fail(e))
    }

    fn opaque_scalar(&self, value: &Opaque) -> Option<Value> {
        let obj = self.boundary.opaque_object(self.py, value.id).ok()?;
        if obj.is_instance_of::<PyBool>() {
            return obj.is_truthy().ok().map(Value::Bool);
        }
        if obj.is_instance_of::<PyInt>() {
            if let Ok(i) = obj.extract::<i64>() {
                return Some(Value::Int(i));
            }
            let exact = self.py.get_type::<PyInt>().call1((obj,)).ok()?;
            let digits = exact.str().ok()?;
            return Some(Value::BigInt(digits.to_str().ok()?.into()));
        }
        if obj.is_instance_of::<PyFloat>() {
            return obj.extract::<f64>().ok().map(Value::Float);
        }
        if let Ok(s) = obj.cast::<PyString>() {
            return s.to_str().ok().map(Value::str);
        }
        None
    }

    fn opaque_is_json_scalar(&self, value: &Opaque) -> bool {
        self.boundary
            .opaque_object(self.py, value.id)
            .is_ok_and(|obj| {
                obj.is_instance_of::<PyBool>()
                    || obj.is_instance_of::<PyInt>()
                    || obj.is_instance_of::<PyFloat>()
                    || obj.is_instance_of::<PyString>()
            })
    }

    fn opaque_eq(&self, a: &Value, b: &Value) -> RResult<bool> {
        let a = self.to_py(a)?;
        let b = self.to_py(b)?;
        a.eq(b).map_err(|e| self.fail(e))
    }

    fn opaque_contains(&self, haystack: &Opaque, needle: &Value) -> RResult<Option<bool>> {
        let obj = self.object(haystack)?;
        if !(obj.is_instance_of::<PyTuple>() || obj.is_instance_of::<PySet>()) {
            return Ok(None);
        }
        let needle = self.to_py(needle)?;
        obj.contains(needle).map(Some).map_err(|e| self.fail(e))
    }

    fn local_to_utc(&self, local: Civil) -> RResult<Civil> {
        let run = || -> PyResult<Civil> {
            let module = self.py.import("datetime")?;
            let naive = module.getattr("datetime")?.call1((
                local.year,
                local.month,
                local.day,
                local.hour,
                local.minute,
                local.second,
                local.microsecond,
            ))?;
            let utc = module.getattr("timezone")?.getattr("utc")?;
            let converted = naive.call_method1("astimezone", (utc,))?;
            let field = |name: &str| -> PyResult<i32> { converted.getattr(name)?.extract::<i32>() };
            Ok(Civil {
                year: field("year")?,
                month: field("month")?,
                day: field("day")?,
                hour: field("hour")?,
                minute: field("minute")?,
                second: field("second")?,
                microsecond: field("microsecond")?,
            })
        };
        run().map_err(|err| {
            if err.is_instance_of::<PyValueError>(self.py) {
                Raise::value(err.value(self.py).to_string())
            } else if err.is_instance_of::<PyTypeError>(self.py) {
                Raise::type_error(err.value(self.py).to_string())
            } else {
                self.fail(err)
            }
        })
    }
}

fn none<'py>(py: Python<'py>) -> Bound<'py, PyAny> {
    py.None().into_bound(py)
}

fn boolean<'py>(py: Python<'py>, value: bool) -> Bound<'py, PyAny> {
    PyBool::new(py, value).to_owned().into_any()
}

fn text<'py>(py: Python<'py>, value: &str) -> Bound<'py, PyAny> {
    PyString::new(py, value).into_any()
}

fn opt_text<'py>(py: Python<'py>, value: Option<&str>) -> Bound<'py, PyAny> {
    value.map_or_else(|| none(py), |v| text(py, v))
}

fn tuple<'py>(py: Python<'py>, items: Vec<Bound<'py, PyAny>>) -> PyResult<Bound<'py, PyAny>> {
    Ok(PyTuple::new(py, items)?.into_any())
}

fn list<'py>(py: Python<'py>, items: Vec<Bound<'py, PyAny>>) -> PyResult<Bound<'py, PyAny>> {
    Ok(PyList::new(py, items)?.into_any())
}

fn values_list<'py>(host: &PyHost<'_, 'py>, values: &[Value]) -> PyResult<Bound<'py, PyAny>> {
    let items = values
        .iter()
        .map(|v| host.boundary.to_py(host.py, v))
        .collect::<PyResult<Vec<_>>>()?;
    list(host.py, items)
}

fn strings_list<'py>(py: Python<'py>, values: &[String]) -> PyResult<Bound<'py, PyAny>> {
    list(py, values.iter().map(|v| text(py, v)).collect())
}

/// `FieldTransformRuleResult` fields, in dataclass order.
fn ftr_tuple<'py>(host: &PyHost<'_, 'py>, r: &FieldTransformResult) -> PyResult<Bound<'py, PyAny>> {
    let py = host.py;
    tuple(
        py,
        vec![
            text(py, &r.output_field),
            text(py, &r.mode),
            opt_text(py, r.rule_id.as_deref()),
            boolean(py, r.success),
            host.boundary.to_py(py, &r.value)?,
            boolean(py, r.recovered_via_default),
            opt_text(py, r.warning_message.as_deref()),
            opt_text(py, r.error_code.as_deref()),
            opt_text(py, r.error_message.as_deref()),
            boolean(py, r.executed),
            boolean(py, r.blocked),
        ],
    )
}

fn ftr_list<'py>(
    host: &PyHost<'_, 'py>,
    results: &[FieldTransformResult],
) -> PyResult<Bound<'py, PyAny>> {
    list(
        host.py,
        results
            .iter()
            .map(|r| ftr_tuple(host, r))
            .collect::<PyResult<Vec<_>>>()?,
    )
}

/// `EnrichmentWarning(code, message, rule_type, target_field)`.
fn warning_list<'py>(py: Python<'py>, warnings: &[Warning]) -> PyResult<Bound<'py, PyAny>> {
    let items = warnings
        .iter()
        .map(|w| {
            tuple(
                py,
                vec![
                    text(py, &w.code),
                    text(py, &w.message),
                    opt_text(py, w.rule_type.as_deref()),
                    opt_text(py, w.target_field.as_deref()),
                ],
            )
        })
        .collect::<PyResult<Vec<_>>>()?;
    list(py, items)
}

/// `(rule_id, output_field, error_code, error_message)`.
fn field_error_list<'py>(py: Python<'py>, errors: &[FieldError]) -> PyResult<Bound<'py, PyAny>> {
    let items = errors
        .iter()
        .map(|e| {
            tuple(
                py,
                vec![
                    opt_text(py, e.rule_id.as_deref()),
                    text(py, &e.output_field),
                    text(py, &e.error_code),
                    text(py, &e.error_message),
                ],
            )
        })
        .collect::<PyResult<Vec<_>>>()?;
    list(py, items)
}

fn map_outcomes<'py>(
    host: &PyHost<'_, 'py>,
    outcomes: &[MapOutcome],
) -> PyResult<Bound<'py, PyAny>> {
    let py = host.py;
    let mut items = Vec::with_capacity(outcomes.len());
    for outcome in outcomes {
        let event_error = match &outcome.event_error {
            Some((code, message)) => tuple(py, vec![text(py, code), text(py, message)])?,
            None => none(py),
        };
        let field_errors = outcome
            .field_errors
            .iter()
            .map(|e| {
                tuple(
                    py,
                    vec![
                        opt_text(py, e.rule_id.as_deref()),
                        text(py, &e.output_field),
                        text(py, &e.error_code),
                        text(py, &e.error_message),
                    ],
                )
            })
            .collect::<PyResult<Vec<_>>>()?;
        items.push(tuple(
            py,
            vec![
                host.boundary.to_py(py, &outcome.mapped)?,
                event_error,
                list(py, field_errors)?,
            ],
        )?);
    }
    list(py, items)
}

fn trace_step<'py>(host: &PyHost<'_, 'py>, s: &TraceStep) -> PyResult<Bound<'py, PyAny>> {
    let py = host.py;
    tuple(
        py,
        vec![
            s.step_index.into_pyobject(py)?.into_any(),
            text(py, &s.rule_type),
            text(py, &s.target_field),
            boolean(py, s.executed),
            boolean(py, s.blocked),
            boolean(py, s.before_present),
            host.boundary.to_py(py, &s.before_value)?,
            boolean(py, s.after_present),
            host.boundary.to_py(py, &s.after_value)?,
            boolean(py, s.changed),
            warning_list(py, &s.warnings)?,
            opt_text(py, s.error_message.as_deref()),
        ],
    )
}

fn convert_list(boundary: &mut Boundary, items: &Bound<'_, PyAny>) -> PyResult<Vec<Value>> {
    items
        .try_iter()?
        .map(|item| boundary.to_value(&item?))
        .collect()
}

fn require_dict(value: &Value, method: &str) -> PyResult<()> {
    if value.as_object().is_none() {
        return Err(PyAttributeError::new_err(format!(
            "'{}' object has no attribute '{method}'",
            value.type_name()
        )));
    }
    Ok(())
}

/// Evaluate one per-field JSONata / regex rule; returns the result fields.
#[pyfunction]
pub fn evaluate_field_transform_rule<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    rule: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let event = boundary.to_value(event)?;
    let rule = boundary.to_value(rule)?;
    let host = PyHost::new(py, &boundary);
    let result = transform::evaluate_field_transform_rule(&event, &rule, &Engines::new(), &host)
        .map_err(|e| host.error(e))?;
    ftr_tuple(&host, &result)
}

/// Apply ordered per-field transforms; returns `(output, results)`.
#[pyfunction]
#[pyo3(signature = (event, rules, initial_output=None))]
pub fn apply_field_transform_rules<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    rules: &Bound<'py, PyAny>,
    initial_output: Option<&Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let event = boundary.to_value(event)?;
    let rules = convert_list(&mut boundary, rules)?;
    let initial = initial_output.map(|o| boundary.to_value(o)).transpose()?;
    require_dict(&event, "update")?;
    let host = PyHost::new(py, &boundary);
    let (output, results) = transform::apply_field_transform_rules(
        &event,
        &rules,
        initial.as_ref(),
        &Engines::new(),
        &host,
    )
    .map_err(|e| host.error(e))?;
    tuple(
        py,
        vec![boundary.to_py(py, &output)?, ftr_list(&host, &results)?],
    )
}

fn full_event_outcome<'py>(
    host: &PyHost<'_, 'py>,
    outcome: &transform::FullEventOutcome,
) -> PyResult<Bound<'py, PyAny>> {
    let py = host.py;
    tuple(
        py,
        vec![
            host.boundary.to_py(py, &outcome.0)?,
            strings_list(py, &outcome.1)?,
            strings_list(py, &outcome.2)?,
        ],
    )
}

/// Full-event mapping dispatch; returns `(mapped, errors, warnings)`.
#[pyfunction]
pub fn apply_full_event_mapping<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    field_mappings: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let event = boundary.to_value(event)?;
    let fm = boundary.to_value(field_mappings)?;
    let host = PyHost::new(py, &boundary);
    let outcome = transform::apply_full_event_mapping(&event, &fm, &Engines::new(), &host)
        .map_err(|e| host.error(e))?;
    full_event_outcome(&host, &outcome)
}

/// `full_event_regex` mapping; returns `(mapped, errors, warnings)`.
#[pyfunction]
pub fn apply_full_event_regex_mapping<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    field_mappings: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let event = boundary.to_value(event)?;
    let fm = boundary.to_value(field_mappings)?;
    require_dict(&fm, "get")?;
    let host = PyHost::new(py, &boundary);
    let fm = fm.as_object().cloned().unwrap_or_default();
    let outcome = transform::apply_full_event_regex_mapping(&event, &fm, &Engines::new(), &host)
        .map_err(|e| host.error(e))?;
    full_event_outcome(&host, &outcome)
}

/// `full_event_jsonata` mapping; returns `(mapped, errors, warnings)`.
#[pyfunction]
pub fn apply_full_event_jsonata_mapping<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    field_mappings: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let event = boundary.to_value(event)?;
    let fm = boundary.to_value(field_mappings)?;
    require_dict(&fm, "get")?;
    let host = PyHost::new(py, &boundary);
    let fm = fm.as_object().cloned().unwrap_or_default();
    let outcome = transform::apply_full_event_jsonata_mapping(&event, &fm, &Engines::new(), &host)
        .map_err(|e| host.error(e))?;
    full_event_outcome(&host, &outcome)
}

/// Basic mapping plus per-field transforms for one event; returns
/// `(mapped, results)`.
#[pyfunction]
pub fn map_event_with_transforms<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    basic: &Bound<'py, PyBasicMapping>,
    rules: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let event = boundary.to_value(event)?;
    let rules = convert_list(&mut boundary, rules)?;
    let host = PyHost::new(py, &boundary);
    let (mapped, results) = transform::map_event_with_transforms(
        &event,
        &basic.get().inner,
        &rules,
        &Engines::new(),
        &host,
    )
    .map_err(|e| host.error(e))?;
    tuple(
        py,
        vec![boundary.to_py(py, &mapped)?, ftr_list(&host, &results)?],
    )
}

/// Batch mapping with per-event `(mapped, event_error, field_errors)`.
#[pyfunction]
pub fn map_batch_with_results<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
    basic: &Bound<'py, PyBasicMapping>,
    rules: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let events = convert_list(&mut boundary, events)?;
    let rules = convert_list(&mut boundary, rules)?;
    let host = PyHost::new(py, &boundary);
    let outcomes = transform::map_batch_with_results(
        &events,
        &basic.get().inner,
        &rules,
        &Engines::new(),
        &host,
    )
    .map_err(|e| host.error(e))?;
    map_outcomes(&host, &outcomes)
}

/// Batch full-event mapping with per-event `(mapped, event_error, field_errors)`.
#[pyfunction]
pub fn map_batch_full_with_results<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
    field_mappings: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let events = convert_list(&mut boundary, events)?;
    let fm = boundary.to_value(field_mappings)?;
    let host = PyHost::new(py, &boundary);
    let outcomes = transform::map_batch_full_with_results(&events, &fm, &Engines::new(), &host)
        .map_err(|e| host.error(e))?;
    map_outcomes(&host, &outcomes)
}

/// Full-event mapping of a batch; the first failure raises `MappingError`.
#[pyfunction]
pub fn map_batch_full_strict<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
    field_mappings: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let events = convert_list(&mut boundary, events)?;
    let fm = boundary.to_value(field_mappings)?;
    let host = PyHost::new(py, &boundary);
    let mapped = transform::map_batch_full_strict(&events, &fm, &Engines::new(), &host)
        .map_err(|e| host.error(e))?;
    values_list(&host, &mapped)
}

/// Basic mapping plus transforms for a batch; the first failure raises
/// `MappingError`.
#[pyfunction]
pub fn map_batch_transform_strict<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
    basic: &Bound<'py, PyBasicMapping>,
    rules: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let events = convert_list(&mut boundary, events)?;
    let rules = convert_list(&mut boundary, rules)?;
    let host = PyHost::new(py, &boundary);
    let mapped = transform::map_batch_transform_strict(
        &events,
        &basic.get().inner,
        &rules,
        &Engines::new(),
        &host,
    )
    .map_err(|e| host.error(e))?;
    values_list(&host, &mapped)
}

/// Enrich one event; returns `(event, warnings, field_errors, transform_results)`.
#[pyfunction]
pub fn enrich_event<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    enrichment: &Bound<'py, PyAny>,
    override_policy: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let policy = boundary.to_value(override_policy)?;
    let event = boundary.to_value(event)?;
    let enrichment = boundary.to_value(enrichment)?;
    let host = PyHost::new(py, &boundary);
    let result = rules::execute_enrichment(&event, &enrichment, &policy, &Engines::new(), &host)
        .map_err(|e| host.error(e))?;
    tuple(
        py,
        vec![
            boundary.to_py(py, &result.event)?,
            warning_list(py, &result.warnings)?,
            field_error_list(py, &result.field_errors)?,
            ftr_list(&host, &result.transform_results)?,
        ],
    )
}

/// Enrich a batch; returns `(events, deduplicated_warnings, field_errors)`.
#[pyfunction]
pub fn enrich_batch<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
    enrichment: &Bound<'py, PyAny>,
    override_policy: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let policy = boundary.to_value(override_policy)?;
    let events = convert_list(&mut boundary, events)?;
    let enrichment = boundary.to_value(enrichment)?;
    let host = PyHost::new(py, &boundary);
    let batch =
        rules::execute_enrichments_batch(&events, &enrichment, &policy, &Engines::new(), &host)
            .map_err(|e| host.error(e))?;
    tuple(
        py,
        vec![
            values_list(&host, &batch.events)?,
            warning_list(py, &batch.warnings)?,
            field_error_list(py, &batch.field_errors)?,
        ],
    )
}

/// Trace the enrichment of one event; returns `(event, steps)`.
#[pyfunction]
#[pyo3(signature = (event, enrichment, override_policy, through_step=None))]
pub fn enrich_trace<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    enrichment: &Bound<'py, PyAny>,
    override_policy: &Bound<'py, PyAny>,
    through_step: Option<i64>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let policy = boundary.to_value(override_policy)?;
    let event = boundary.to_value(event)?;
    let enrichment = boundary.to_value(enrichment)?;
    let host = PyHost::new(py, &boundary);
    let trace = rules::execute_enrichment_trace(
        &event,
        &enrichment,
        &policy,
        through_step,
        &Engines::new(),
        &host,
    )
    .map_err(|e| host.error(e))?;
    let steps = trace
        .steps
        .iter()
        .map(|s| trace_step(&host, s))
        .collect::<PyResult<Vec<_>>>()?;
    tuple(
        py,
        vec![boundary.to_py(py, &trace.event)?, list(py, steps)?],
    )
}

/// `(True, value)` on success, `(False, message)` for an
/// `ExpressionEvaluationError`; other failures raise.
fn expression_outcome<'py>(
    host: &PyHost<'_, 'py>,
    outcome: Result<Value, Fail>,
) -> PyResult<Bound<'py, PyAny>> {
    let py = host.py;
    match outcome {
        Ok(value) => tuple(
            py,
            vec![boolean(py, true), host.boundary.to_py(py, &value)?],
        ),
        Err(Fail::Expr(message)) => tuple(py, vec![boolean(py, false), text(py, &message)]),
        Err(Fail::Raise(err)) => Err(host.error(err)),
    }
}

fn expression_event(boundary: &mut Boundary, event: &Bound<'_, PyAny>) -> PyResult<Value> {
    let value = boundary.to_value(event)?;
    require_dict(&value, "get")?;
    Ok(value)
}

/// Evaluate a calculated expression; see [`expression_outcome`].
#[pyfunction]
pub fn evaluate_calculated_expression<'py>(
    py: Python<'py>,
    expression: &str,
    event: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let event = expression_event(&mut boundary, event)?;
    let host = PyHost::new(py, &boundary);
    let map = event.as_object().cloned().unwrap_or_default();
    expression_outcome(
        &host,
        expression::evaluate_calculated_expression(expression, &map, &host),
    )
}

/// Evaluate an operator expression; see [`expression_outcome`].
#[pyfunction]
pub fn evaluate_operator_expression<'py>(
    py: Python<'py>,
    expression: &str,
    event: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let event = expression_event(&mut boundary, event)?;
    let host = PyHost::new(py, &boundary);
    let map = event.as_object().cloned().unwrap_or_default();
    expression_outcome(
        &host,
        expression::evaluate_operator_expression(expression, &map, &host),
    )
}

/// Evaluate a Conditional-rule `when` clause; see [`expression_outcome`].
#[pyfunction]
pub fn evaluate_condition_expression<'py>(
    py: Python<'py>,
    condition: &str,
    event: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let event = expression_event(&mut boundary, event)?;
    let host = PyHost::new(py, &boundary);
    let map = event.as_object().cloned().unwrap_or_default();
    expression_outcome(
        &host,
        expression::evaluate_condition_expression(condition, &map, &host).map(Value::Bool),
    )
}

/// Why `expression` cannot be evaluated, or `None`.
#[pyfunction]
pub fn expression_syntax_error(py: Python<'_>, expression: &str) -> PyResult<Option<String>> {
    let boundary = Boundary::new();
    let host = PyHost::new(py, &boundary);
    expression::expression_syntax_error(expression).map_err(|e| host.error(e))
}

/// The `{{ field }}` references of an expression (`_FIELD_REF_RE.findall`).
#[pyfunction]
pub fn expression_field_references(expression: &str) -> Vec<String> {
    expression::field_references(expression)
}

/// Why `pattern` is not a valid regex for the data plane, or `None`.
#[pyfunction]
pub fn validate_regex(pattern: &str) -> Option<String> {
    transform::regex_compile_error(pattern)
}

/// Why `expression` is not a valid JSONata expression, or `None`.
#[pyfunction]
pub fn validate_jsonata(expression: &str) -> Option<String> {
    transform::jsonata_compile_error(expression)
}

/// Copy of `event` without internal `__` keys (at any depth).
#[pyfunction]
pub fn sanitize_delivery_event<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let value = boundary.to_value(event)?;
    require_dict(&value, "keys")?;
    boundary.to_py(py, &safety::sanitize_delivery_event(&value))
}

fn field_event(boundary: &mut Boundary, event: &Bound<'_, PyAny>) -> PyResult<Value> {
    let value = boundary.to_value(event)?;
    require_dict(&value, "get")?;
    Ok(value)
}

/// Value at a dot path, `None` when missing.
#[pyfunction]
pub fn get_field_value<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    path: &str,
) -> PyResult<Bound<'py, PyAny>> {
    let mut boundary = Boundary::new();
    let value = field_event(&mut boundary, event)?;
    let map = value.as_object().cloned().unwrap_or_default();
    boundary.to_py(py, &fields::get_field_value(&map, path))
}

/// True when the dot path resolves to a present value (`None` leaves count).
#[pyfunction]
pub fn has_field_value(event: &Bound<'_, PyAny>, path: &str) -> PyResult<bool> {
    let mut boundary = Boundary::new();
    let value = field_event(&mut boundary, event)?;
    Ok(value
        .as_object()
        .is_some_and(|m| fields::has_field_value(m, path)))
}

/// True for a writable dot path (`a.b_1`, never `__internal`).
#[pyfunction]
pub fn is_valid_field_path(path: &str) -> bool {
    fields::is_valid_field_path(path)
}

/// Resolve `key` in a built-in lookup table.
#[pyfunction]
pub fn lookup_value(table_name: &str, key: &str) -> Option<&'static str> {
    lookup::lookup_value(table_name, key)
}

/// True when `name` names a built-in lookup table.
#[pyfunction]
pub fn lookup_table_exists(name: &str) -> bool {
    lookup::table_exists(name)
}
