//! Classification of host (Python) scalars that the core value model keeps opaque.
//!
//! The boundary keeps anything outside the JSON data model as an opaque handle
//! (subclasses of `str`/`int`/`float`, strings with lone surrogates, `datetime`,
//! `Decimal`, ...). Detection and masking must treat them exactly like the
//! Python implementation did with `isinstance` checks, so the binding resolves
//! each handle into a [`HostScalar`] once per call.

use std::sync::Arc;

use drc_core::{Opaque, Value};

/// What an opaque host scalar is, as far as `isinstance` checks are concerned.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HostScalar {
    /// An instance of `str` (subclass, or a string with lone surrogates), as code points.
    Str(Vec<u32>),
    /// An instance of `int` that is not exactly `int`, with its `str()` text.
    Int(String),
    /// An instance of `float` that is not exactly `float`, with its `str()` text.
    Float(String),
    /// Anything else (`datetime`, `Decimal`, `bytes`, tuples, ...).
    Other,
}

const OTHER: HostScalar = HostScalar::Other;

/// Per-call table of opaque scalars, plus strings synthesized by masking that
/// cannot be represented as UTF-8 (they contain lone surrogates).
#[derive(Debug, Default)]
pub struct HostTable {
    kinds: Vec<HostScalar>,
    base: usize,
}

impl HostTable {
    /// Table for the opaque handles `0..kinds.len()` of one boundary crossing.
    #[must_use]
    pub fn new(kinds: Vec<HostScalar>) -> Self {
        let base = kinds.len();
        Self { kinds, base }
    }

    /// Resolve an opaque handle (unknown handles are treated as [`HostScalar::Other`]).
    #[must_use]
    pub fn kind(&self, opaque: &Opaque) -> &HostScalar {
        usize::try_from(opaque.id)
            .ok()
            .and_then(|i| self.kinds.get(i))
            .unwrap_or(&OTHER)
    }

    /// Register a new string made of code points that include lone surrogates and
    /// return the opaque value standing for it.
    pub fn synthesize(&mut self, cps: Vec<u32>) -> Value {
        let id = u32::try_from(self.kinds.len()).unwrap_or(u32::MAX);
        self.kinds.push(HostScalar::Str(cps));
        Value::Opaque(Arc::new(Opaque {
            id,
            type_name: Arc::from("str"),
        }))
    }

    /// Strings synthesized during this call, in handle order after the input handles.
    #[must_use]
    pub fn synthesized(&self) -> &[HostScalar] {
        &self.kinds[self.base..]
    }

    /// Number of input handles (the first synthesized handle id).
    #[must_use]
    pub fn base(&self) -> usize {
        self.base
    }
}
