//! JSONata expression engine for the Data Relay Control data plane.
//!
//! A pure Rust implementation whose observable behavior follows the Python
//! package `jsonata-python` 0.7.2, the engine it replaces: same grammar, same
//! built-in function library, same error codes and messages, and Python number
//! semantics (exact integers of any size, IEEE floats, Python rounding and
//! formatting).
//!
//! API contract (stable for callers in `drc-plane`):
//!
//! * [`Expression::compile`] parses an expression once; an [`Expression`] is
//!   `Send + Sync + Clone` and can be shared between threads.
//! * [`Expression::evaluate`] evaluates it against an input [`Value`];
//!   `Ok(None)` is JSONata *undefined*. Like the reference implementation,
//!   a top-level `null` result is also reported as `Ok(None)`.
//! * Failures carry the JSONata error code (for example `S0201`, `T2001`).
//!   Failures that the reference raised as plain Python exceptions carry the
//!   Python exception class name (`TypeError`, `ValueError`, ...) and message.
//!
//! Evaluation is bounded: a wall-clock timeout (`D1012`, default
//! [`DEFAULT_TIMEOUT`]), an optional depth limit (`D1011`), and a stack guard
//! that reports runaway recursion as `RecursionError` instead of overflowing
//! the thread stack.
//!
//! Module layout: [`lexer`](crate) and `parser` build the `ast`; `eval` is the
//! evaluator; `functions/*` hold the built-in library (`datetime`, `format`
//! for number pictures, `regexfn`, ...); `error` holds codes and messages;
//! `value`, `number`, `bigint` and `decimal` model Python values.

#![forbid(unsafe_code)]

mod ast;
mod bigint;
mod convert;
mod decimal;
mod error;
mod eval;
mod functions;
mod lexer;
mod number;
mod parser;
mod regex;
mod signature;
mod stringify;
mod value;

use std::cell::{Cell, RefCell};
use std::collections::HashMap;
use std::fmt;
use std::rc::Rc;
use std::sync::Arc;
use std::time::Duration;

use drc_core::Value;

use crate::error::JErr;
pub use crate::error::JsonataError;
use crate::eval::{Ev, Limits, STACK_EXHAUSTED};
use crate::value::{F_OUTER, F_SEQUENCE, Frame, JV};

/// Default wall-clock limit of one evaluation.
pub const DEFAULT_TIMEOUT: Duration = Duration::from_secs(10);

/// Stack the evaluator may use on the calling thread before it moves the
/// evaluation to a dedicated thread with a large stack.
const CALLER_STACK_BUDGET: usize = 384 * 1024;
/// Stack size of the dedicated thread used for deeply recursive evaluations.
const DEEP_STACK_SIZE: usize = 96 * 1024 * 1024;
/// Stack the evaluator may use on the dedicated thread.
const DEEP_STACK_BUDGET: usize = 80 * 1024 * 1024;

/// Options of [`Expression::evaluate_with`].
#[derive(Debug, Clone)]
pub struct EvalOptions {
    /// Extra variable bindings (names without the leading `$`), like the
    /// `bindings` argument of the reference `Jsonata.evaluate`.
    pub bindings: Vec<(String, Value)>,
    /// Wall-clock limit (`D1012`); `None` disables it.
    pub timeout: Option<Duration>,
    /// Evaluation depth limit (`D1011`), counted like the reference `Timebox`.
    pub max_depth: Option<usize>,
}

impl Default for EvalOptions {
    fn default() -> Self {
        Self {
            bindings: Vec::new(),
            timeout: Some(DEFAULT_TIMEOUT),
            max_depth: None,
        }
    }
}

/// A compiled JSONata expression.
#[derive(Clone)]
pub struct Expression {
    source: Arc<str>,
    ast: Arc<ast::Node>,
}

impl fmt::Debug for Expression {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Expression")
            .field("source", &self.source)
            .finish_non_exhaustive()
    }
}

impl Expression {
    /// Parse a JSONata expression.
    pub fn compile(source: &str) -> Result<Self, JsonataError> {
        let ast = parser::parse(source).map_err(JErr::into_public)?;
        Ok(Self {
            source: Arc::from(source),
            ast,
        })
    }

    /// The expression text.
    #[must_use]
    pub fn source(&self) -> &str {
        &self.source
    }

    /// Evaluate against `input` with the default options. `Ok(None)` means
    /// JSONata undefined.
    pub fn evaluate(&self, input: &Value) -> Result<Option<Value>, JsonataError> {
        self.evaluate_with(input, &EvalOptions::default())
    }

    /// Evaluate against `input` with explicit bindings and limits.
    pub fn evaluate_with(
        &self,
        input: &Value,
        options: &EvalOptions,
    ) -> Result<Option<Value>, JsonataError> {
        let timestamp = now_millis();
        let first = run(
            &self.ast,
            input,
            options,
            timestamp,
            CALLER_STACK_BUDGET,
            false,
        );
        let result = match first {
            Err(e) if e.code == STACK_EXHAUSTED => std::thread::scope(|scope| {
                let worker = std::thread::Builder::new()
                    .name("drc-jsonata-deep".into())
                    .stack_size(DEEP_STACK_SIZE)
                    .spawn_scoped(scope, || {
                        run(
                            &self.ast,
                            input,
                            options,
                            timestamp,
                            DEEP_STACK_BUDGET,
                            true,
                        )
                    });
                match worker {
                    Ok(handle) => handle.join().unwrap_or_else(|_| Err(recursion_error())),
                    Err(_) => Err(recursion_error()),
                }
            }),
            other => other,
        };
        result.map_err(JErr::into_public)
    }
}

fn recursion_error() -> JErr {
    JErr::py("RecursionError", "maximum recursion depth exceeded")
}

/// `Timebox.current_milli_time()`: `round(time.time() * 1000)`.
fn now_millis() -> i64 {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default();
    (now.as_secs_f64() * 1000.0).round_ties_even() as i64
}

/// One evaluation (`Jsonata.evaluate`).
fn run(
    ast: &Arc<ast::Node>,
    input: &Value,
    options: &EvalOptions,
    timestamp: i64,
    stack_budget: usize,
    stack_is_final: bool,
) -> Result<Option<Value>, JErr> {
    let root = Rc::new(Frame {
        bindings: RefCell::new(HashMap::new()),
        parent: None,
        is_parallel_call: Cell::new(false),
    });
    let limits = Limits {
        max_depth: options.max_depth,
        timeout_ms: options
            .timeout
            .map(|d| u64::try_from(d.as_millis()).unwrap_or(u64::MAX)),
        stack_budget,
        stack_is_final,
    };
    let ev = Ev::new(limits, timestamp, root.clone());
    let result = (|| {
        let env = if options.bindings.is_empty() {
            root.clone()
        } else {
            let frame = ev.create_frame(Some(root.clone()));
            for (name, value) in &options.bindings {
                frame.bind(name, convert::to_jv(value)?);
            }
            frame
        };
        let data = convert::to_jv(input)?;
        env.bind("$", data.clone());
        let data = match &data {
            JV::Arr(a) if !a.flag(F_SEQUENCE) => {
                JV::jlist_flags(vec![data.clone()], F_SEQUENCE | F_OUTER)
            }
            _ => data,
        };
        let out = ev.eval(ast, &data, &env)?;
        if matches!(out, JV::Null) {
            // `Utils.convert_nulls` turns a top-level NULL_VALUE into None.
            return Ok(None);
        }
        convert::from_jv(&out)
    })();
    ev.release();
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    fn eval(expr: &str, input: &Value) -> Result<Option<Value>, JsonataError> {
        Expression::compile(expr)?.evaluate(input)
    }

    fn json(text: &str) -> Value {
        drc_core::json::parse(text).expect("valid JSON")
    }

    #[test]
    fn expression_is_send_sync_clone() {
        fn check<T: Send + Sync + Clone>() {}
        check::<Expression>();
    }

    #[test]
    fn basic_paths() {
        let data = json(r#"{"a": {"b": [1, 2, 3]}, "s": "x"}"#);
        assert_eq!(eval("a.b[1]", &data).unwrap(), Some(Value::Int(2)));
        assert_eq!(eval("$sum(a.b)", &data).unwrap(), Some(Value::Int(6)));
        assert_eq!(eval("nothing", &data).unwrap(), None);
        assert_eq!(eval("null", &data).unwrap(), None);
        assert_eq!(eval("[null]", &data).unwrap(), Some(json("[null]")));
        assert_eq!(eval("s & 'y'", &data).unwrap(), Some(Value::str("xy")));
    }

    #[test]
    fn errors_carry_codes() {
        let err = Expression::compile("a +").unwrap_err();
        assert_eq!(err.code, "S0207");
        let err = eval("'a' + 1", &Value::Null).unwrap_err();
        assert_eq!(err.code, "T2001");
    }

    #[test]
    fn array_input_is_wrapped() {
        let data = json("[1, 2, 3]");
        assert_eq!(eval("$", &data).unwrap(), Some(json("[1, 2, 3]")));
        assert_eq!(eval("$$", &data).unwrap(), Some(json("[1, 2, 3]")));
        assert_eq!(eval("$[1]", &data).unwrap(), Some(Value::Int(2)));
    }

    #[test]
    fn bindings_and_limits() {
        let expr = Expression::compile("$x + 1").unwrap();
        let opts = EvalOptions {
            bindings: vec![("x".into(), Value::Int(41))],
            ..EvalOptions::default()
        };
        assert_eq!(
            expr.evaluate_with(&Value::Null, &opts).unwrap(),
            Some(Value::Int(42))
        );

        let looping =
            Expression::compile("($f := function($n){ $n > 0 ? $f($n) : 0 }; $f(1))").unwrap();
        let opts = EvalOptions {
            timeout: Some(Duration::from_millis(50)),
            ..EvalOptions::default()
        };
        let err = looping.evaluate_with(&Value::Null, &opts).unwrap_err();
        assert!(
            err.code == "D1012" || err.code == "RecursionError",
            "{err:?}"
        );

        let opts = EvalOptions {
            max_depth: Some(10),
            ..EvalOptions::default()
        };
        let deep =
            Expression::compile("($f := function($n){ $n = 0 ? 0 : 1 + $f($n - 1) }; $f(100))")
                .unwrap();
        assert_eq!(
            deep.evaluate_with(&Value::Null, &opts).unwrap_err().code,
            "D1011"
        );
    }

    #[test]
    fn deep_recursion_moves_to_large_stack() {
        let expr =
            Expression::compile("($f := function($n){ $n = 0 ? 0 : 1 + $f($n - 1) }; $f(3000))")
                .unwrap();
        assert_eq!(expr.evaluate(&Value::Null).unwrap(), Some(Value::Int(3000)));
    }

    #[test]
    fn big_integers_are_exact() {
        let data = json(r#"{"n": 123456789012345678901234567890, "m": 9007199254740993}"#);
        assert_eq!(
            eval("n", &data).unwrap(),
            Some(json("123456789012345678901234567890"))
        );
        assert_eq!(
            eval("m", &data).unwrap(),
            Some(Value::Int(9_007_199_254_740_993))
        );
        assert_eq!(
            eval("$string(m)", &data).unwrap(),
            Some(Value::str("9007199254740992"))
        );
    }
}
