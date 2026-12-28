//! JSON-like value model with exact integer semantics and copy-on-write containers.

use std::sync::Arc;

use indexmap::IndexMap;

/// Insertion-ordered object map (matches Python `dict` ordering semantics).
pub type Map = IndexMap<Arc<str>, Value, ahash::RandomState>;

/// Create an empty [`Map`].
#[must_use]
pub fn new_map() -> Map {
    Map::with_hasher(ahash::RandomState::new())
}

/// Handle to a host-language scalar that is not part of the JSON data model
/// (for example `datetime`, `Decimal`, `bytes`, tuples, or strings containing
/// lone surrogates). The data plane treats it as an opaque scalar and returns
/// the very same host object on output; it never inspects or copies it.
#[derive(Debug)]
pub struct Opaque {
    /// Index into the host-side side table that owns the object.
    pub id: u32,
    /// Host type name, used only for diagnostics (for example `datetime`).
    pub type_name: Arc<str>,
}

/// A JSON-like value.
///
/// * Integers keep exact Python semantics: values that fit `i64` are [`Value::Int`],
///   larger magnitudes are [`Value::BigInt`] holding canonical decimal digits.
/// * Containers are `Arc`-shared; use [`Value::object_mut`] / [`Value::array_mut`]
///   to mutate with copy-on-write.
#[derive(Clone, Debug)]
pub enum Value {
    Null,
    Bool(bool),
    Int(i64),
    /// Integer outside the `i64` range, canonical decimal text (optional leading `-`).
    BigInt(Arc<str>),
    Float(f64),
    Str(Arc<str>),
    Array(Arc<Vec<Value>>),
    Object(Arc<Map>),
    Opaque(Arc<Opaque>),
}

impl Value {
    #[must_use]
    pub fn str(s: impl AsRef<str>) -> Self {
        Self::Str(Arc::from(s.as_ref()))
    }

    #[must_use]
    pub fn array(items: Vec<Value>) -> Self {
        Self::Array(Arc::new(items))
    }

    #[must_use]
    pub fn object(map: Map) -> Self {
        Self::Object(Arc::new(map))
    }

    /// Python-style type name used in diagnostics (`dict`, `list`, `NoneType`, ...).
    #[must_use]
    pub fn type_name(&self) -> &str {
        match self {
            Self::Null => "NoneType",
            Self::Bool(_) => "bool",
            Self::Int(_) | Self::BigInt(_) => "int",
            Self::Float(_) => "float",
            Self::Str(_) => "str",
            Self::Array(_) => "list",
            Self::Object(_) => "dict",
            Self::Opaque(o) => &o.type_name,
        }
    }

    #[must_use]
    pub fn is_null(&self) -> bool {
        matches!(self, Self::Null)
    }

    /// True for JSON scalars (`None`, bool, number, str).
    #[must_use]
    pub fn is_primitive(&self) -> bool {
        matches!(
            self,
            Self::Null
                | Self::Bool(_)
                | Self::Int(_)
                | Self::BigInt(_)
                | Self::Float(_)
                | Self::Str(_)
        )
    }

    #[must_use]
    pub fn as_object(&self) -> Option<&Map> {
        match self {
            Self::Object(m) => Some(m),
            _ => None,
        }
    }

    #[must_use]
    pub fn as_array(&self) -> Option<&[Value]> {
        match self {
            Self::Array(a) => Some(a),
            _ => None,
        }
    }

    #[must_use]
    pub fn as_str(&self) -> Option<&str> {
        match self {
            Self::Str(s) => Some(s),
            _ => None,
        }
    }

    /// Copy-on-write mutable access to an object's map.
    pub fn object_mut(&mut self) -> Option<&mut Map> {
        match self {
            Self::Object(m) => Some(Arc::make_mut(m)),
            _ => None,
        }
    }

    /// Copy-on-write mutable access to an array's items.
    pub fn array_mut(&mut self) -> Option<&mut Vec<Value>> {
        match self {
            Self::Array(a) => Some(Arc::make_mut(a)),
            _ => None,
        }
    }

    /// Look up `key` in an object; `None` when this is not an object or key is absent.
    #[must_use]
    pub fn get(&self, key: &str) -> Option<&Value> {
        self.as_object().and_then(|m| m.get(key))
    }

    /// Python truthiness for JSON values (`bool(x)`); opaque scalars are truthy.
    #[must_use]
    pub fn truthy(&self) -> bool {
        match self {
            Self::Null => false,
            Self::Bool(b) => *b,
            Self::Int(i) => *i != 0,
            Self::BigInt(_) => true,
            Self::Float(f) => *f != 0.0,
            Self::Str(s) => !s.is_empty(),
            Self::Array(a) => !a.is_empty(),
            Self::Object(o) => !o.is_empty(),
            Self::Opaque(_) => true,
        }
    }

    /// True when both values are the same `Arc` allocation (cheap identity check).
    #[must_use]
    pub fn ptr_eq(&self, other: &Value) -> bool {
        match (self, other) {
            (Self::Array(a), Self::Array(b)) => Arc::ptr_eq(a, b),
            (Self::Object(a), Self::Object(b)) => Arc::ptr_eq(a, b),
            (Self::Str(a), Self::Str(b)) => Arc::ptr_eq(a, b),
            _ => false,
        }
    }
}

impl PartialEq for Value {
    /// Structural equality. `Int` and `Float` never compare equal here; use
    /// [`Value::py_eq`] for Python `==` semantics.
    fn eq(&self, other: &Self) -> bool {
        match (self, other) {
            (Self::Null, Self::Null) => true,
            (Self::Bool(a), Self::Bool(b)) => a == b,
            (Self::Int(a), Self::Int(b)) => a == b,
            (Self::BigInt(a), Self::BigInt(b)) => a == b,
            (Self::Float(a), Self::Float(b)) => a == b || (a.is_nan() && b.is_nan()),
            (Self::Str(a), Self::Str(b)) => a == b,
            (Self::Array(a), Self::Array(b)) => Arc::ptr_eq(a, b) || a == b,
            (Self::Object(a), Self::Object(b)) => Arc::ptr_eq(a, b) || a == b,
            (Self::Opaque(a), Self::Opaque(b)) => a.id == b.id,
            _ => false,
        }
    }
}

impl Value {
    /// Python `==` semantics for JSON values: `True == 1`, `1 == 1.0`; dict equality is
    /// order-insensitive; `NaN != NaN`.
    #[must_use]
    pub fn py_eq(&self, other: &Value) -> bool {
        fn num(v: &Value) -> Option<f64> {
            match v {
                Value::Bool(b) => Some(f64::from(u8::from(*b))),
                Value::Int(i) => Some(*i as f64),
                Value::Float(f) => Some(*f),
                _ => None,
            }
        }
        match (self, other) {
            (Self::Int(a), Self::Int(b)) => a == b,
            (Self::Int(a), Self::Bool(b)) | (Self::Bool(b), Self::Int(a)) => *a == i64::from(*b),
            (Self::Int(a), Self::Float(b)) | (Self::Float(b), Self::Int(a)) => {
                (*a as f64) == *b && (*b as i64) == *a
            }
            (Self::Bool(_) | Self::Float(_), Self::Bool(_) | Self::Float(_)) => {
                num(self) == num(other)
            }
            (Self::BigInt(a), Self::BigInt(b)) => a == b,
            (Self::Array(a), Self::Array(b)) => {
                a.len() == b.len() && a.iter().zip(b.iter()).all(|(x, y)| x.py_eq(y))
            }
            (Self::Object(a), Self::Object(b)) => {
                a.len() == b.len() && a.iter().all(|(k, v)| b.get(k).is_some_and(|w| v.py_eq(w)))
            }
            (Self::Null, Self::Null) => true,
            (Self::Str(a), Self::Str(b)) => a == b,
            (Self::Opaque(a), Self::Opaque(b)) => a.id == b.id,
            _ => false,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn copy_on_write_isolates_clones() {
        let mut m = new_map();
        m.insert(Arc::from("a"), Value::Int(1));
        let original = Value::object(m);
        let mut copy = original.clone();
        assert!(copy.ptr_eq(&original));
        copy.object_mut()
            .unwrap()
            .insert(Arc::from("b"), Value::Int(2));
        assert!(!copy.ptr_eq(&original));
        assert_eq!(original.as_object().unwrap().len(), 1);
        assert_eq!(copy.as_object().unwrap().len(), 2);
    }

    #[test]
    fn python_equality_rules() {
        assert!(Value::Int(1).py_eq(&Value::Float(1.0)));
        assert!(Value::Bool(true).py_eq(&Value::Int(1)));
        assert!(!Value::Float(f64::NAN).py_eq(&Value::Float(f64::NAN)));
        assert!(!Value::Str(Arc::from("1")).py_eq(&Value::Int(1)));
    }

    #[test]
    fn truthiness_matches_python() {
        assert!(!Value::Null.truthy());
        assert!(!Value::array(vec![]).truthy());
        assert!(!Value::Float(0.0).truthy());
        assert!(Value::str("0").truthy());
    }
}
