//! JSONata expression engine for the Data Relay Control data plane.
//!
//! API contract (stable for callers in `drc-plane`):
//!
//! * [`Expression::compile`] parses an expression once.
//! * [`Expression::evaluate`] evaluates it against an input [`Value`];
//!   `Ok(None)` is JSONata *undefined*.
//! * Failures carry the JSONata error code (for example `S0201`, `T2001`).

#![forbid(unsafe_code)]

use drc_core::Value;
use thiserror::Error;

/// A JSONata compile or evaluation failure.
#[derive(Debug, Clone, Error, PartialEq, Eq)]
#[error("{message}")]
pub struct JsonataError {
    /// JSONata error code (`S0201`, `T2001`, ...).
    pub code: String,
    /// Human-readable message.
    pub message: String,
    /// Character position in the expression, when known.
    pub position: Option<usize>,
}

/// A compiled JSONata expression.
#[derive(Debug, Clone)]
pub struct Expression {
    source: String,
}

impl Expression {
    /// Parse a JSONata expression.
    pub fn compile(source: &str) -> Result<Self, JsonataError> {
        Ok(Self {
            source: source.to_owned(),
        })
    }

    /// The expression text.
    #[must_use]
    pub fn source(&self) -> &str {
        &self.source
    }

    /// Evaluate against `input`. `Ok(None)` means JSONata undefined.
    pub fn evaluate(&self, _input: &Value) -> Result<Option<Value>, JsonataError> {
        Err(JsonataError {
            code: "D0000".into(),
            message: "JSONata evaluator is not implemented yet".into(),
            position: None,
        })
    }
}
