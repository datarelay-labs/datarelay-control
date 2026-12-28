//! Enrichment stage, calculated expressions and the Python-compatible
//! primitives they rely on.
//!
//! These rules used to run in the Python control plane. Operator-visible
//! results (values, warnings, error codes and messages) must stay identical
//! after the move, so the Python semantics the rules relied on (`str()`,
//! `repr()`, `int()`, `float()`, the numeric tower, `datetime.fromisoformat`)
//! are reproduced in [`pyobj`], [`num`] and [`datetime`].
//!
//! Values outside the JSON model ([`Value::Opaque`], for example `datetime`)
//! are rendered by the [`Host`] that owns them, so `str(value)` keeps the host
//! text.

pub mod datetime;
pub mod expression;
pub mod fields;
pub mod lookup;
pub mod num;
pub mod pyobj;
pub mod rules;
pub mod safety;

use drc_core::{Opaque, Value};

use crate::error::{ErrorKind, PlaneError};

/// The Python exception class a data-plane failure becomes at the boundary.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RaiseKind {
    /// A control-plane exception (`ParserError`, `MappingError`, `EnrichmentError`).
    Plane(ErrorKind),
    /// `ValueError`.
    Value,
    /// `TypeError`.
    Type,
    /// `AttributeError`.
    Attribute,
    /// `OverflowError`.
    Overflow,
    /// `RecursionError`.
    Recursion,
    /// `OSError` with the given errno.
    Os(i32),
    /// The host failed while handling an opaque value; the host keeps the
    /// original exception and re-raises it.
    Host,
}

/// A failure that aborts the current call, raised as a Python exception.
///
/// Rule-level problems (a regex that does not match, a failed lookup) are not
/// failures: they are reported as warnings or field errors. `Raise` is used
/// exactly where the Python implementation let an exception escape.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Raise {
    pub kind: RaiseKind,
    pub message: String,
}

impl Raise {
    #[must_use]
    pub fn new(kind: RaiseKind, message: impl Into<String>) -> Self {
        Self {
            kind,
            message: message.into(),
        }
    }

    #[must_use]
    pub fn value(message: impl Into<String>) -> Self {
        Self::new(RaiseKind::Value, message)
    }

    #[must_use]
    pub fn type_error(message: impl Into<String>) -> Self {
        Self::new(RaiseKind::Type, message)
    }

    #[must_use]
    pub fn overflow(message: impl Into<String>) -> Self {
        Self::new(RaiseKind::Overflow, message)
    }

    #[must_use]
    pub fn recursion() -> Self {
        Self::new(RaiseKind::Recursion, "maximum recursion depth exceeded")
    }

    #[must_use]
    pub fn mapping(message: impl Into<String>) -> Self {
        Self::new(RaiseKind::Plane(ErrorKind::Mapping), message)
    }

    #[must_use]
    pub fn enrichment(message: impl Into<String>) -> Self {
        Self::new(RaiseKind::Plane(ErrorKind::Enrichment), message)
    }

    /// `AttributeError` raised when a non-dict configuration is used as a dict.
    #[must_use]
    pub fn no_items(value: &Value) -> Self {
        Self::new(
            RaiseKind::Attribute,
            format!("'{}' object has no attribute 'items'", value.type_name()),
        )
    }
}

impl From<PlaneError> for Raise {
    fn from(err: PlaneError) -> Self {
        Self {
            kind: RaiseKind::Plane(err.kind),
            message: err.message,
        }
    }
}

impl std::fmt::Display for Raise {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for Raise {}

/// Result of an operation that can raise.
pub type RResult<T> = Result<T, Raise>;

/// Calendar fields of a naive datetime (proleptic Gregorian, microsecond precision).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Civil {
    pub year: i32,
    pub month: i32,
    pub day: i32,
    pub hour: i32,
    pub minute: i32,
    pub second: i32,
    pub microsecond: i32,
}

/// Services of the host language for values the data plane cannot interpret.
pub trait Host {
    /// `str(value)`.
    fn opaque_str(&self, value: &Opaque) -> RResult<String>;
    /// `repr(value)`.
    fn opaque_repr(&self, value: &Opaque) -> RResult<String>;
    /// `bool(value)`.
    fn opaque_truthy(&self, value: &Opaque) -> RResult<bool>;
    /// The value as its base scalar when it is an instance of a subclass of
    /// `int`, `float` or `str` (for example an `IntEnum` member).
    fn opaque_scalar(&self, value: &Opaque) -> Option<Value>;
    /// `isinstance(value, bool | int | float | str)`.
    fn opaque_is_json_scalar(&self, value: &Opaque) -> bool;
    /// `a == b` where at least one side is opaque.
    fn opaque_eq(&self, a: &Value, b: &Value) -> RResult<bool>;
    /// `needle in haystack` when the opaque value is a `list`, `tuple` or
    /// `set` (subclasses included); `None` for any other value.
    fn opaque_contains(&self, haystack: &Opaque, needle: &Value) -> RResult<Option<bool>>;
    /// `naive.astimezone(timezone.utc)` for a naive datetime in the host's
    /// local time zone, returned as naive UTC fields.
    fn local_to_utc(&self, local: Civil) -> RResult<Civil>;
}

/// Host for pure-Rust callers and tests: opaque values render as `<type>`
/// and local time is UTC.
#[derive(Debug, Default, Clone, Copy)]
pub struct PlainHost;

impl Host for PlainHost {
    fn opaque_str(&self, value: &Opaque) -> RResult<String> {
        Ok(format!("<{}>", value.type_name))
    }

    fn opaque_repr(&self, value: &Opaque) -> RResult<String> {
        Ok(format!("<{}>", value.type_name))
    }

    fn opaque_truthy(&self, _value: &Opaque) -> RResult<bool> {
        Ok(true)
    }

    fn opaque_scalar(&self, _value: &Opaque) -> Option<Value> {
        None
    }

    fn opaque_is_json_scalar(&self, _value: &Opaque) -> bool {
        false
    }

    fn opaque_eq(&self, a: &Value, b: &Value) -> RResult<bool> {
        Ok(matches!((a, b), (Value::Opaque(x), Value::Opaque(y)) if x.id == y.id))
    }

    fn opaque_contains(&self, _haystack: &Opaque, _needle: &Value) -> RResult<Option<bool>> {
        Ok(None)
    }

    fn local_to_utc(&self, local: Civil) -> RResult<Civil> {
        Ok(local)
    }
}
