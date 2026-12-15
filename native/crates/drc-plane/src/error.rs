//! Failure categories of the data plane.
//!
//! The control plane owns the Python exception classes. Each [`ErrorKind`]
//! maps to one of them at the Python boundary, so existing `except` clauses
//! keep working.

/// Which control-plane exception a [`PlaneError`] becomes.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ErrorKind {
    /// An expression could not be compiled (`ParserError`).
    Parser,
    /// Extraction or mapping failed (`MappingError`).
    Mapping,
    /// Enrichment failed (`EnrichmentError`).
    Enrichment,
    /// An internal consistency check failed (`ValueError`).
    Value,
}

/// A data-plane failure with the exact operator-visible message.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
#[error("{message}")]
pub struct PlaneError {
    pub kind: ErrorKind,
    pub message: String,
}

impl PlaneError {
    #[must_use]
    pub fn parser(message: impl Into<String>) -> Self {
        Self {
            kind: ErrorKind::Parser,
            message: message.into(),
        }
    }

    #[must_use]
    pub fn mapping(message: impl Into<String>) -> Self {
        Self {
            kind: ErrorKind::Mapping,
            message: message.into(),
        }
    }

    #[must_use]
    pub fn enrichment(message: impl Into<String>) -> Self {
        Self {
            kind: ErrorKind::Enrichment,
            message: message.into(),
        }
    }

    #[must_use]
    pub fn value(message: impl Into<String>) -> Self {
        Self {
            kind: ErrorKind::Value,
            message: message.into(),
        }
    }
}

pub type Result<T> = std::result::Result<T, PlaneError>;
