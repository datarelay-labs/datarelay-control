//! Conversion between `drc_core::Value` and the runtime value model.

use std::sync::Arc;

use drc_core::Value;

use crate::bigint::BigInt;
use crate::error::{JErr, JResult};
use crate::number::from_big;
use crate::value::{JV, new_obj_map};

/// Nesting limit standing in for Python's recursion limit on deep values.
const MAX_NESTING: usize = 9000;

fn unsupported(type_name: &str) -> JErr {
    JErr::value_error(format!(
        "Only JSON types (values, Map, List) are allowed as input. Unsupported type: <class '{type_name}'>"
    ))
}

/// Input data (`Value::Null` is Python `None`). Opaque values fail like `validate_input`.
pub(crate) fn to_jv(v: &Value) -> JResult<JV> {
    convert_in(v, 0)
}

fn convert_in(v: &Value, depth: usize) -> JResult<JV> {
    if depth > MAX_NESTING {
        return Err(JErr::py(
            "RecursionError",
            "maximum recursion depth exceeded",
        ));
    }
    Ok(match v {
        Value::Null => JV::Undef,
        Value::Bool(b) => JV::Bool(*b),
        Value::Int(i) => JV::Int(*i),
        Value::BigInt(s) => match BigInt::parse(s) {
            Some(b) => from_big(b),
            None => return Err(JErr::value_error(format!("invalid integer literal {s}"))),
        },
        Value::Float(f) => JV::Float(*f),
        Value::Str(s) => JV::Str(s.clone()),
        Value::Array(items) => JV::list(
            items
                .iter()
                .map(|i| convert_in(i, depth + 1))
                .collect::<JResult<_>>()?,
        ),
        Value::Object(map) => {
            let mut m = new_obj_map();
            for (k, item) in map.iter() {
                m.insert(k.clone(), convert_in(item, depth + 1)?);
            }
            JV::obj(m)
        }
        Value::Opaque(o) => return Err(unsupported(&o.type_name)),
    })
}

/// Lenient conversion of parsed JSON (used by `$clone` of a string).
pub(crate) fn from_value(v: &Value) -> JV {
    to_jv(v).unwrap_or(JV::Undef)
}

/// Output conversion (`Utils.convert_nulls`); `None` is undefined.
///
/// Function values have no JSON representation and are returned as `null`.
pub(crate) fn from_jv(v: &JV) -> JResult<Option<Value>> {
    if v.is_undef() {
        return Ok(None);
    }
    convert_out(v, 0).map(Some)
}

fn convert_out(v: &JV, depth: usize) -> JResult<Value> {
    if depth > MAX_NESTING {
        return Err(JErr::py(
            "RecursionError",
            "maximum recursion depth exceeded",
        ));
    }
    Ok(match v {
        JV::Undef | JV::Null | JV::Func(_) => Value::Null,
        JV::Bool(b) => Value::Bool(*b),
        JV::Int(i) => Value::Int(*i),
        JV::Big(b) => match b.to_i64() {
            Some(i) => Value::Int(i),
            None => Value::BigInt(Arc::from(b.to_string())),
        },
        JV::Float(f) => Value::Float(*f),
        JV::Str(s) => Value::Str(s.clone()),
        JV::Arr(a) => Value::Array(Arc::new(
            a.items
                .iter()
                .map(|i| convert_out(i, depth + 1))
                .collect::<JResult<_>>()?,
        )),
        JV::Obj(o) => {
            let mut m = drc_core::value::new_map();
            for (k, item) in o.map.borrow().iter() {
                m.insert(k.clone(), convert_out(item, depth + 1)?);
            }
            Value::Object(Arc::new(m))
        }
    })
}
