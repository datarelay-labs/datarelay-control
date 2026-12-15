//! Error types for JSONPath compilation and evaluation.

/// Which stage rejected the expression (jsonpath-ng distinguishes lexer and parser errors).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ParseErrorKind {
    Lexer,
    Parser,
}

/// The expression is not valid JSONPath (jsonpath-ng 1.16 grammar).
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
#[error("{message}")]
pub struct ParseError {
    pub kind: ParseErrorKind,
    pub message: String,
}

impl ParseError {
    #[must_use]
    pub fn lexer(message: String) -> Self {
        Self {
            kind: ParseErrorKind::Lexer,
            message,
        }
    }

    #[must_use]
    pub fn parser(message: String) -> Self {
        Self {
            kind: ParseErrorKind::Parser,
            message,
        }
    }
}

/// A well-formed expression failed during evaluation.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum EvalError {
    /// `` `parent` `` was evaluated on a node without a parent.
    #[error("JSONPath `parent` operator evaluated on a node without a parent")]
    NoParent,
    /// The deprecated `&` (intersection) operator is parsed but never evaluated by jsonpath-ng.
    #[error("JSONPath intersection operator `&` is not implemented")]
    IntersectNotImplemented,
    /// A slice with step 0 (Python rejects it).
    #[error("slice step cannot be zero")]
    SliceStepZero,
}
