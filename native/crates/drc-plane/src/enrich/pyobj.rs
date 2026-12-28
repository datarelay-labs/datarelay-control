//! Python object protocol over [`Value`]: `str()`, `repr()`, `bool()`, `==`,
//! `int()` and `float()` with CPython 3.12 semantics.

use std::str::FromStr;

use drc_core::json::MAX_DEPTH;
use drc_core::{Map, Value, pyfloat, pystr};
use num_bigint::BigInt;
use num_traits::ToPrimitive;

use super::num::{self, Num};
use super::{Host, RResult, Raise, RaiseKind};

/// First code point of each run of ten Unicode decimal digits (category Nd)
/// in Unicode 15.0, the database of CPython 3.12.
const DECIMAL_ZEROS: [u32; 68] = [
    0x30, 0x660, 0x6f0, 0x7c0, 0x966, 0x9e6, 0xa66, 0xae6, 0xb66, 0xbe6, 0xc66, 0xce6, 0xd66,
    0xde6, 0xe50, 0xed0, 0xf20, 0x1040, 0x1090, 0x17e0, 0x1810, 0x1946, 0x19d0, 0x1a80, 0x1a90,
    0x1b50, 0x1bb0, 0x1c40, 0x1c50, 0xa620, 0xa8d0, 0xa900, 0xa9d0, 0xa9f0, 0xaa50, 0xabf0, 0xff10,
    0x104a0, 0x10d30, 0x11066, 0x110f0, 0x11136, 0x111d0, 0x112f0, 0x11450, 0x114d0, 0x11650,
    0x116c0, 0x11730, 0x118e0, 0x11950, 0x11c50, 0x11d50, 0x11da0, 0x11f50, 0x16a60, 0x16ac0,
    0x16b50, 0x1d7ce, 0x1d7d8, 0x1d7e2, 0x1d7ec, 0x1d7f6, 0x1e140, 0x1e2f0, 0x1e4f0, 0x1e950,
    0x1fbf0,
];

/// Decimal value of a Unicode decimal digit (`\d` in Python `re`, accepted by
/// `int()` and `float()`).
#[must_use]
pub fn decimal_value(c: char) -> Option<u32> {
    let cp = c as u32;
    if cp < 0x80 {
        return c.to_digit(10);
    }
    let idx = DECIMAL_ZEROS.partition_point(|&z| z <= cp);
    if idx == 0 {
        return None;
    }
    let zero = DECIMAL_ZEROS[idx - 1];
    (cp - zero < 10).then_some(cp - zero)
}

/// `str.lower()`.
#[must_use]
pub fn lower(s: &str) -> String {
    s.to_lowercase()
}

/// `str.upper()`.
#[must_use]
pub fn upper(s: &str) -> String {
    s.to_uppercase()
}

fn scalar_text(value: &Value) -> Option<String> {
    Some(match value {
        Value::Null => "None".to_owned(),
        Value::Bool(true) => "True".to_owned(),
        Value::Bool(false) => "False".to_owned(),
        Value::Int(i) => i.to_string(),
        Value::BigInt(digits) => digits.to_string(),
        Value::Float(f) => pyfloat::repr(*f),
        _ => return None,
    })
}

/// `str(value)`.
pub fn py_str(value: &Value, host: &dyn Host) -> RResult<String> {
    match value {
        Value::Str(s) => Ok(s.to_string()),
        Value::Opaque(o) => host.opaque_str(o),
        Value::Array(_) | Value::Object(_) => py_repr(value, host),
        other => Ok(scalar_text(other).unwrap_or_default()),
    }
}

/// `repr(value)`.
pub fn py_repr(value: &Value, host: &dyn Host) -> RResult<String> {
    let mut out = String::new();
    write_repr(&mut out, value, host, 0)?;
    Ok(out)
}

fn write_repr(out: &mut String, value: &Value, host: &dyn Host, depth: usize) -> RResult<()> {
    if depth > MAX_DEPTH {
        return Err(Raise::new(
            RaiseKind::Recursion,
            "maximum recursion depth exceeded while getting the repr of an object",
        ));
    }
    match value {
        Value::Str(s) => out.push_str(&pystr::repr(s)),
        Value::Opaque(o) => out.push_str(&host.opaque_repr(o)?),
        Value::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                write_repr(out, item, host, depth + 1)?;
            }
            out.push(']');
        }
        Value::Object(map) => {
            out.push('{');
            for (i, (k, v)) in map.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                out.push_str(&pystr::repr(k));
                out.push_str(": ");
                write_repr(out, v, host, depth + 1)?;
            }
            out.push('}');
        }
        other => out.push_str(&scalar_text(other).unwrap_or_default()),
    }
    Ok(())
}

/// `bool(value)`.
pub fn truthy(value: &Value, host: &dyn Host) -> RResult<bool> {
    match value {
        Value::Opaque(o) => host.opaque_truthy(o),
        other => Ok(other.truthy()),
    }
}

/// `str(value)` where `None` becomes the empty string (the `_coerce_str`
/// helper of the expression language).
pub fn coerce_str(value: &Value, host: &dyn Host) -> RResult<String> {
    if value.is_null() {
        Ok(String::new())
    } else {
        py_str(value, host)
    }
}

/// The value seen through `isinstance` checks: scalar subclasses behave as
/// their base scalar.
#[must_use]
pub fn as_scalar(value: &Value, host: &dyn Host) -> Value {
    match value {
        Value::Opaque(o) => host.opaque_scalar(o).unwrap_or_else(|| value.clone()),
        other => other.clone(),
    }
}

/// The text of a `str` (or `str` subclass) value.
#[must_use]
pub fn as_text(value: &Value, host: &dyn Host) -> Option<String> {
    match value {
        Value::Str(s) => Some(s.to_string()),
        Value::Opaque(o) => match host.opaque_scalar(o) {
            Some(Value::Str(s)) => Some(s.to_string()),
            _ => None,
        },
        _ => None,
    }
}

/// `a == b`.
pub fn py_eq(a: &Value, b: &Value, host: &dyn Host) -> RResult<bool> {
    eq_inner(a, b, host, false, false)
}

/// `a == b` between two snapshots of the same data: floats nested in
/// containers compare by identity first in Python, so a `nan` copied from one
/// snapshot to the other still compares equal there (but not at top level).
pub fn py_eq_snapshot(a: &Value, b: &Value, host: &dyn Host) -> RResult<bool> {
    eq_inner(a, b, host, true, false)
}

fn eq_inner(a: &Value, b: &Value, host: &dyn Host, snapshot: bool, nested: bool) -> RResult<bool> {
    if matches!(a, Value::Opaque(_)) || matches!(b, Value::Opaque(_)) {
        return host.opaque_eq(a, b);
    }
    if let (Some(x), Some(y)) = (number(a), number(b)) {
        let both_nan =
            matches!((&x, &y), (Num::Float(fx), Num::Float(fy)) if fx.is_nan() && fy.is_nan());
        if snapshot && nested && both_nan {
            return Ok(true);
        }
        return Ok(num::eq(&x, &y));
    }
    Ok(match (a, b) {
        (Value::Null, Value::Null) => true,
        (Value::Str(x), Value::Str(y)) => x == y,
        (Value::Array(x), Value::Array(y)) => {
            if x.len() != y.len() {
                return Ok(false);
            }
            for (p, q) in x.iter().zip(y.iter()) {
                if !eq_inner(p, q, host, snapshot, true)? {
                    return Ok(false);
                }
            }
            true
        }
        (Value::Object(x), Value::Object(y)) => {
            if x.len() != y.len() {
                return Ok(false);
            }
            for (k, p) in x.iter() {
                let Some(q) = y.get(k) else { return Ok(false) };
                if !eq_inner(p, q, host, snapshot, true)? {
                    return Ok(false);
                }
            }
            true
        }
        _ => false,
    })
}

/// Numeric view for `==` (booleans are integers).
fn number(value: &Value) -> Option<Num> {
    match value {
        Value::Bool(b) => Some(Num::Int(BigInt::from(u8::from(*b)))),
        Value::Int(_) | Value::BigInt(_) | Value::Float(_) => Num::from_value(value),
        _ => None,
    }
}

/// Error raised by `int(text)` for text that is not an integer literal.
fn invalid_int_literal(original: &str) -> Raise {
    let repr: String = pystr::repr(original).chars().take(200).collect();
    Raise::value(format!("invalid literal for int() with base 10: {repr}"))
}

/// `_PyUnicode_TransformDecimalAndSpaceToASCII`: Unicode whitespace becomes a
/// space and Unicode decimal digits become ASCII digits; any other non-ASCII
/// character ends the text with `?`.
fn to_ascii_digits(text: &str) -> Vec<u8> {
    let mut out = Vec::with_capacity(text.len());
    for c in text.chars() {
        if (c as u32) < 127 {
            out.push(c as u8);
        } else if pystr::is_space(c) {
            out.push(b' ');
        } else if let Some(d) = decimal_value(c) {
            out.push(b'0' + d as u8);
        } else {
            out.push(b'?');
            break;
        }
    }
    out
}

fn ascii_space(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | 0x0b | 0x0c | b'\r')
}

/// `int(text)` (base 10), including the 4300-digit conversion limit.
pub fn parse_int(text: &str) -> RResult<BigInt> {
    let bytes = to_ascii_digits(text);
    let at = |i: usize| bytes.get(i).copied().unwrap_or(0);
    let mut p = 0;
    while at(p) != 0 && ascii_space(at(p)) {
        p += 1;
    }
    let mut negative = false;
    if at(p) == b'+' {
        p += 1;
    } else if at(p) == b'-' {
        negative = true;
        p += 1;
    }
    if at(p) == b'_' {
        return Err(invalid_int_literal(text));
    }
    let start = p;
    let mut digits = String::new();
    let mut prev = 0u8;
    while at(p).is_ascii_digit() || at(p) == b'_' {
        if at(p) == b'_' {
            if prev == b'_' {
                return Err(invalid_int_literal(text));
            }
        } else {
            digits.push(at(p) as char);
        }
        prev = at(p);
        p += 1;
    }
    if prev == b'_' {
        return Err(invalid_int_literal(text));
    }
    if digits.len() > 4300 {
        return Err(Raise::value(format!(
            "Exceeds the limit (4300 digits) for integer string conversion: value has {} digits; \
             use sys.set_int_max_str_digits() to increase the limit",
            digits.len()
        )));
    }
    if p == start {
        return Err(invalid_int_literal(text));
    }
    while at(p) != 0 && ascii_space(at(p)) {
        p += 1;
    }
    if p != bytes.len() {
        return Err(invalid_int_literal(text));
    }
    let magnitude = BigInt::from_str(&digits).map_err(|_| invalid_int_literal(text))?;
    Ok(if negative { -magnitude } else { magnitude })
}

fn invalid_float_literal(original: &str) -> Raise {
    Raise::value(format!(
        "could not convert string to float: {}",
        pystr::repr(original)
    ))
}

/// `float(text)`.
pub fn parse_float(text: &str) -> RResult<f64> {
    let bytes = to_ascii_digits(text);
    let mut lo = 0;
    let mut hi = bytes.len();
    while lo < hi && ascii_space(bytes[lo]) {
        lo += 1;
    }
    while hi > lo && ascii_space(bytes[hi - 1]) {
        hi -= 1;
    }
    let body = &bytes[lo..hi];
    let cleaned: Vec<u8> = if body.contains(&b'_') {
        let mut out = Vec::with_capacity(body.len());
        let mut prev = 0u8;
        for &b in body {
            if b == b'_' {
                if !prev.is_ascii_digit() {
                    return Err(invalid_float_literal(text));
                }
            } else {
                if prev == b'_' && !b.is_ascii_digit() {
                    return Err(invalid_float_literal(text));
                }
                out.push(b);
            }
            prev = b;
        }
        if prev == b'_' {
            return Err(invalid_float_literal(text));
        }
        out
    } else {
        body.to_vec()
    };
    if !float_grammar(&cleaned) {
        return Err(invalid_float_literal(text));
    }
    let s = std::str::from_utf8(&cleaned).map_err(|_| invalid_float_literal(text))?;
    let unsigned = s.trim_start_matches(['+', '-']);
    let negative = s.starts_with('-');
    let lowered = unsigned.to_ascii_lowercase();
    let magnitude = match lowered.as_str() {
        "inf" | "infinity" => f64::INFINITY,
        "nan" => f64::NAN,
        _ => f64::from_str(unsigned).map_err(|_| invalid_float_literal(text))?,
    };
    Ok(if negative { -magnitude } else { magnitude })
}

/// The decimal literal grammar of `PyOS_string_to_double`.
fn float_grammar(s: &[u8]) -> bool {
    let mut i = 0;
    if matches!(s.first(), Some(b'+' | b'-')) {
        i = 1;
    }
    let rest = &s[i..];
    let lowered = rest.to_ascii_lowercase();
    if lowered == b"inf" || lowered == b"infinity" || lowered == b"nan" {
        return true;
    }
    let mut mantissa_digits = 0;
    while i < s.len() && s[i].is_ascii_digit() {
        i += 1;
        mantissa_digits += 1;
    }
    if i < s.len() && s[i] == b'.' {
        i += 1;
        while i < s.len() && s[i].is_ascii_digit() {
            i += 1;
            mantissa_digits += 1;
        }
    }
    if mantissa_digits == 0 {
        return false;
    }
    if i < s.len() && (s[i] == b'e' || s[i] == b'E') {
        i += 1;
        if i < s.len() && (s[i] == b'+' || s[i] == b'-') {
            i += 1;
        }
        let exp_start = i;
        while i < s.len() && s[i].is_ascii_digit() {
            i += 1;
        }
        if i == exp_start {
            return false;
        }
    }
    i == s.len()
}

/// `int(value)` for configuration values (`TypeError`, `ValueError` and
/// `OverflowError` as raised by Python).
pub fn py_int(value: &Value, host: &dyn Host) -> RResult<BigInt> {
    match value {
        Value::Bool(b) => Ok(BigInt::from(u8::from(*b))),
        Value::Int(_) | Value::BigInt(_) => match Num::from_value(value) {
            Some(Num::Int(i)) => Ok(i),
            _ => Err(Raise::value("invalid integer")),
        },
        Value::Float(f) => {
            if f.is_nan() {
                Err(Raise::value("cannot convert float NaN to integer"))
            } else if f.is_infinite() {
                Err(Raise::overflow("cannot convert float infinity to integer"))
            } else {
                Ok(num::float_to_int(f.trunc()))
            }
        }
        Value::Str(s) => parse_int(s),
        Value::Opaque(o) => match host.opaque_scalar(o) {
            Some(scalar) => py_int(&scalar, host),
            None => Err(Raise::type_error(format!(
                "int() argument must be a string, a bytes-like object or a real number, not '{}'",
                o.type_name
            ))),
        },
        other => Err(Raise::type_error(format!(
            "int() argument must be a string, a bytes-like object or a real number, not '{}'",
            other.type_name()
        ))),
    }
}

/// `float(value)` for a number (`bool`, `int` or `float`).
pub fn py_float_of_number(value: &Value, host: &dyn Host) -> RResult<Option<f64>> {
    Ok(match as_scalar(value, host) {
        Value::Bool(b) => Some(f64::from(u8::from(b))),
        Value::Float(f) => Some(f),
        v @ (Value::Int(_) | Value::BigInt(_)) => match Num::from_value(&v) {
            Some(Num::Int(i)) => Some(num::int_to_f64(&i)?),
            _ => None,
        },
        _ => None,
    })
}

/// Python `x or y or ... or default` over dict lookups.
pub fn first_truthy(map: &Map, keys: &[&str], default: Value, host: &dyn Host) -> RResult<Value> {
    for key in keys {
        if let Some(v) = map.get(*key) {
            if truthy(v, host)? {
                return Ok(v.clone());
            }
        }
    }
    Ok(default)
}

/// `str(map.get(k1) or map.get(k2) or ... or "").strip()`.
pub fn first_text(map: &Map, keys: &[&str], host: &dyn Host) -> RResult<String> {
    let value = first_truthy(map, keys, Value::str(""), host)?;
    Ok(pystr::strip(&py_str(&value, host)?).to_owned())
}

/// `i64` view of an exact integer, saturating (only used for comparisons
/// against small bounds such as group counts).
#[must_use]
pub fn saturating_i64(value: &BigInt) -> i64 {
    value
        .to_i64()
        .unwrap_or(if value.sign() == num_bigint::Sign::Minus {
            i64::MIN
        } else {
            i64::MAX
        })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::enrich::PlainHost;

    #[test]
    fn decimal_digits() {
        assert_eq!(decimal_value('7'), Some(7));
        assert_eq!(decimal_value('\u{0663}'), Some(3));
        assert_eq!(decimal_value('\u{1fbf9}'), Some(9));
        assert_eq!(decimal_value('\u{00b2}'), None);
        assert_eq!(decimal_value('a'), None);
    }

    #[test]
    fn int_parsing_matches_python() {
        assert_eq!(
            parse_int(" \u{0663}\u{0664}_5 ").unwrap(),
            BigInt::from(345)
        );
        assert_eq!(parse_int("-007").unwrap(), BigInt::from(-7));
        assert!(parse_int("1__0").is_err());
        assert!(parse_int("_1").is_err());
        assert!(parse_int("1_").is_err());
        assert!(parse_int("").is_err());
        assert!(parse_int("1.0").is_err());
        assert_eq!(
            parse_int("abc").unwrap_err().message,
            "invalid literal for int() with base 10: 'abc'"
        );
        let big = "1".repeat(5000);
        assert_eq!(
            parse_int(&big).unwrap_err().message,
            "Exceeds the limit (4300 digits) for integer string conversion: value has 5000 digits; \
             use sys.set_int_max_str_digits() to increase the limit"
        );
        assert_eq!(
            parse_int("123456789012345678901234567890")
                .unwrap()
                .to_string(),
            "123456789012345678901234567890"
        );
    }

    #[test]
    fn float_parsing_matches_python() {
        assert_eq!(parse_float(" 1_0.5 ").unwrap(), 10.5);
        assert_eq!(parse_float(".5").unwrap(), 0.5);
        assert_eq!(parse_float("5.").unwrap(), 5.0);
        assert_eq!(parse_float("1e3").unwrap(), 1000.0);
        assert!(parse_float("-Infinity").unwrap().is_infinite());
        assert!(parse_float("nan").unwrap().is_nan());
        assert_eq!(parse_float("1e999").unwrap(), f64::INFINITY);
        assert!(parse_float("1_.5").is_err());
        assert!(parse_float("1e").is_err());
        assert!(parse_float("0x10").is_err());
        assert!(parse_float("inf_").is_err());
        assert_eq!(parse_float("\u{0661}.\u{0665}").unwrap(), 1.5);
    }

    #[test]
    fn str_and_repr() {
        let host = PlainHost;
        let v = drc_core::json::parse(r#"{"a": [1, 2.0, "x'y", null, true], "b": {"c": 1e20}}"#)
            .unwrap();
        assert_eq!(
            py_str(&v, &host).unwrap(),
            r#"{'a': [1, 2.0, "x'y", None, True], 'b': {'c': 1e+20}}"#
        );
        assert_eq!(py_str(&Value::Float(-0.0), &host).unwrap(), "-0.0");
        assert_eq!(py_repr(&Value::str("a"), &host).unwrap(), "'a'");
    }

    #[test]
    fn equality_is_exact() {
        let host = PlainHost;
        let big = Value::BigInt("9007199254740993".into());
        assert!(!py_eq(&big, &Value::Float(9_007_199_254_740_992.0), &host).unwrap());
        assert!(py_eq(&Value::Int(1), &Value::Bool(true), &host).unwrap());
        assert!(py_eq(&Value::Int(2), &Value::Float(2.0), &host).unwrap());
        assert!(!py_eq(&Value::Float(f64::NAN), &Value::Float(f64::NAN), &host).unwrap());
        let a = Value::array(vec![Value::Float(f64::NAN)]);
        assert!(py_eq_snapshot(&a, &a.clone(), &host).unwrap());
    }

    #[test]
    fn int_of_values() {
        let host = PlainHost;
        assert_eq!(py_int(&Value::Float(2.9), &host).unwrap(), BigInt::from(2));
        assert_eq!(py_int(&Value::Bool(true), &host).unwrap(), BigInt::from(1));
        assert_eq!(
            py_int(&Value::Float(f64::INFINITY), &host)
                .unwrap_err()
                .kind,
            RaiseKind::Overflow
        );
        assert_eq!(
            py_int(&Value::Null, &host).unwrap_err().kind,
            RaiseKind::Type
        );
        assert_eq!(
            py_int(&Value::str("2.0"), &host).unwrap_err().kind,
            RaiseKind::Value
        );
    }
}
