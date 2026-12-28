//! Number semantics of the reference implementation (`Utils.convert_number`,
//! `Utils.is_numeric`, float arithmetic with Python exceptions).

use std::sync::Arc;

use crate::bigint::BigInt;
use crate::error::{JErr, JResult};
use crate::value::{JV, Num};

pub(crate) fn overflow_error() -> JErr {
    JErr::py("OverflowError", "int too large to convert to float")
}

/// `Utils.is_numeric`: ints are numeric, NaN is not, infinities raise D1001.
pub(crate) fn is_numeric(v: &JV) -> JResult<bool> {
    match v {
        JV::Int(_) | JV::Big(_) => Ok(true),
        JV::Float(f) => {
            if f.is_nan() {
                Ok(false)
            } else if f.is_infinite() {
                Err(JErr::with1("D1001", 0, drc_core::pyfloat::repr(*f)))
            } else {
                Ok(true)
            }
        }
        _ => Ok(false),
    }
}

/// Python `float(v)` for numbers (and bools).
pub(crate) fn to_f64(v: &JV) -> JResult<f64> {
    match v {
        JV::Int(i) => Ok(*i as f64),
        JV::Big(b) => b.to_f64().ok_or_else(overflow_error),
        JV::Float(f) => Ok(*f),
        JV::Bool(b) => Ok(if *b { 1.0 } else { 0.0 }),
        _ => Err(JErr::type_error(format!(
            "float() argument must be a string or a real number, not '{}'",
            v.py_type_name()
        ))),
    }
}

/// Exact integer value of an integral finite float (`int(f)`).
pub(crate) fn int_of_integral(f: f64) -> JV {
    if f.abs() < 9.223_372_036_854_775e18 {
        JV::Int(f as i64)
    } else {
        JV::Big(Arc::new(BigInt::from_f64_integral(f)))
    }
}

/// Python `int(f)` (truncation) for finite floats; errors like Python otherwise.
pub(crate) fn py_int_of_float(f: f64) -> JResult<JV> {
    if f.is_nan() {
        return Err(JErr::value_error("cannot convert float NaN to integer"));
    }
    if f.is_infinite() {
        return Err(JErr::py(
            "OverflowError",
            "cannot convert float infinity to integer",
        ));
    }
    Ok(int_of_integral(f.trunc()))
}

/// `Utils.convert_number` for a float argument.
pub(crate) fn convert_float(f: f64) -> JResult<JV> {
    if f.is_nan() {
        return Ok(JV::Undef);
    }
    if f.is_infinite() {
        return Err(JErr::with1("D1001", 0, drc_core::pyfloat::repr(f)));
    }
    if f.fract() == 0.0 {
        Ok(int_of_integral(f))
    } else {
        Ok(JV::Float(f))
    }
}

/// Lexer variant returning the AST constant.
pub(crate) fn convert_f64(f: f64) -> JResult<Num> {
    Ok(match convert_float(f)? {
        JV::Int(i) => Num::Int(i),
        JV::Big(b) => Num::Big(b),
        JV::Float(x) => Num::Float(x),
        _ => Num::Float(f),
    })
}

/// `Utils.convert_number` for any value (ints stay exact when representable as float).
pub(crate) fn convert_number(v: &JV) -> JResult<JV> {
    match v {
        JV::Float(f) => convert_float(*f),
        JV::Int(i) => {
            let f = *i as f64;
            // int(n) == float(n): exact comparison.
            if f.abs() < 9.223_372_036_854_775e18 && f as i64 == *i {
                Ok(JV::Int(*i))
            } else {
                Ok(JV::Float(f))
            }
        }
        JV::Big(b) => {
            let f = b.to_f64().ok_or_else(overflow_error)?;
            if BigInt::from_f64_integral(f) == **b {
                Ok(JV::Big(b.clone()))
            } else {
                Ok(JV::Float(f))
            }
        }
        JV::Bool(_) => Ok(JV::Undef),
        _ => Ok(JV::Undef),
    }
}

/// Normalize an exact integer: `Int` when it fits `i64`.
pub(crate) fn from_big(b: BigInt) -> JV {
    match b.to_i64() {
        Some(i) => JV::Int(i),
        None => JV::Big(Arc::new(b)),
    }
}

/// Python `math.fmod`.
pub(crate) fn py_fmod(a: f64, b: f64) -> JResult<f64> {
    if b == 0.0 || a.is_infinite() {
        if a.is_nan() || b.is_nan() {
            return Ok(f64::NAN);
        }
        return Err(JErr::value_error("math domain error"));
    }
    Ok(a % b)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn convert_number_semantics() {
        assert!(matches!(convert_float(2.0).unwrap(), JV::Int(2)));
        assert!(matches!(convert_float(2.5).unwrap(), JV::Float(f) if f == 2.5));
        assert!(matches!(convert_float(f64::NAN).unwrap(), JV::Undef));
        assert_eq!(convert_float(f64::INFINITY).unwrap_err().code, "D1001");
        assert!(matches!(
            convert_number(&JV::Int(9_007_199_254_740_993)).unwrap(),
            JV::Float(_)
        ));
        assert!(matches!(
            convert_number(&JV::Int(9_007_199_254_740_992)).unwrap(),
            JV::Int(_)
        ));
        match convert_float(1e20).unwrap() {
            JV::Big(b) => assert_eq!(b.to_string(), "100000000000000000000"),
            _ => panic!("expected big int"),
        }
    }
}
