//! JSONPath engine compatible with jsonpath-ng 1.16 (the dialect persisted in
//! Data Relay Control mapping configuration).
//!
//! Supported syntax: `$`, relative paths, `.field`, `['quoted']`, `[a,b]`,
//! `[n]`, `[a,b]` indices, negative indices, slices with step, `*`, `[*]`, `..`,
//! `` `this` `` / `` `parent` ``, `where` / `wherenot` and the deprecated `|`
//! union. Expressions are validated at compile time with the same lexer and
//! grammar rules as jsonpath-ng, so invalid persisted paths are still rejected.

#![forbid(unsafe_code)]

mod error;
mod eval;
mod lexer;
mod parser;

use std::sync::Arc;

use drc_core::Value;

pub use error::{EvalError, ParseError, ParseErrorKind};
pub use eval::{Match, Seg, slice_indices};
pub use parser::Path;

/// The root expression used for `None`, blank or whitespace-only paths.
pub const ROOT: &str = "$";

/// Normalize a user supplied path: blank means the whole document (`$`).
#[must_use]
pub fn normalize(path: Option<&str>) -> &str {
    match path.map(drc_core::pystr::strip) {
        None | Some("") => ROOT,
        Some(p) => p,
    }
}

/// A compiled, immutable JSONPath expression (cheap to clone and share).
#[derive(Debug, Clone)]
pub struct JsonPath {
    source: Arc<str>,
    ast: Arc<Path>,
}

impl JsonPath {
    /// Compile an expression exactly as written (no normalization).
    pub fn compile(source: &str) -> Result<Self, ParseError> {
        Ok(Self {
            source: Arc::from(source),
            ast: Arc::new(parser::parse(source)?),
        })
    }

    /// Compile after applying [`normalize`].
    pub fn compile_normalized(path: Option<&str>) -> Result<Self, ParseError> {
        Self::compile(normalize(path))
    }

    #[must_use]
    pub fn source(&self) -> &str {
        &self.source
    }

    #[must_use]
    pub fn ast(&self) -> &Path {
        &self.ast
    }

    /// True when the expression is exactly `$` (selects the whole document).
    #[must_use]
    pub fn is_root(&self) -> bool {
        matches!(*self.ast, Path::Root)
    }

    /// All matches with their concrete paths.
    pub fn find(&self, root: &Value) -> Result<Vec<Match>, EvalError> {
        eval::find(&self.ast, root)
    }

    /// All matched values.
    pub fn find_values(&self, root: &Value) -> Result<Vec<Value>, EvalError> {
        Ok(self.find(root)?.into_iter().map(|m| m.value).collect())
    }

    /// The first match, evaluating the whole expression like jsonpath-ng does.
    pub fn find_first(&self, root: &Value) -> Result<Option<Match>, EvalError> {
        eval::find_first(&self.ast, root)
    }
}
