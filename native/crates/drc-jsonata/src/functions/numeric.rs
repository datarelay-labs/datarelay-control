//! Numeric and boolean functions.

use std::sync::Arc;

use super::{arg, parse_py_float, parse_py_int};
use crate::bigint::{BigInt, true_div};
use crate::decimal::{Dec, PREC, Rounding};
use crate::error::{JErr, JResult};
use crate::eval::{Ev, to_boolean};
use crate::number::{from_big, int_of_integral, overflow_error, to_f64};
use crate::value::{JV, num_cmp, to_big};

fn items(v: &JV) -> Vec<JV> {
    match v {
        JV::Arr(a) => a.items.clone(),
        JV::Str(s) => s.chars().map(|c| JV::string(c.to_string())).collect(),
        JV::Obj(o) => o.map.borrow().keys().map(|k| JV::Str(k.clone())).collect(),
        other => vec![other.clone()],
    }
}

fn unsupported(op: &str, a: &JV, b: &JV) -> JErr {
    JErr::type_error(format!(
        "unsupported operand type(s) for {op}: '{}' and '{}'",
        a.py_type_name(),
        b.py_type_name()
    ))
}

/// Python `a + b` for numbers (exact ints, floats otherwise).
fn py_add(a: &JV, b: &JV) -> JResult<JV> {
    match (a, b) {
        (JV::Int(_) | JV::Big(_), JV::Int(_) | JV::Big(_)) => {
            Ok(from_big(to_big(a).add(&to_big(b))))
        }
        (JV::Int(_) | JV::Big(_) | JV::Float(_), JV::Int(_) | JV::Big(_) | JV::Float(_)) => {
            Ok(JV::Float(to_f64(a)? + to_f64(b)?))
        }
        _ => Err(unsupported("+", a, b)),
    }
}

/// CPython 3.12 builtin `sum` (with its int fast path and Neumaier float summation).
pub(crate) fn py_sum(values: &[JV]) -> JResult<JV> {
    let mut idx = 0;
    let mut i_result: i64 = 0;
    // Integer fast path.
    let mut result: JV;
    loop {
        let Some(item) = values.get(idx) else {
            return Ok(JV::Int(i_result));
        };
        idx += 1;
        let as_long = match item {
            JV::Int(b) => Some(*b),
            JV::Bool(b) => Some(i64::from(*b)),
            _ => None,
        };
        if let Some(b) = as_long {
            if let Some(s) = i_result.checked_add(b) {
                i_result = s;
                continue;
            }
        }
        result = py_add(&JV::Int(i_result), item)?;
        break;
    }
    if let JV::Float(f0) = result {
        let mut f_result = f0;
        let mut c = 0.0f64;
        loop {
            let Some(item) = values.get(idx) else {
                if c != 0.0 && c.is_finite() {
                    f_result += c;
                }
                return Ok(JV::Float(f_result));
            };
            idx += 1;
            match item {
                JV::Float(x) => {
                    let x = *x;
                    let t = f_result + x;
                    if f_result.abs() >= x.abs() {
                        c += (f_result - t) + x;
                    } else {
                        c += (x - t) + f_result;
                    }
                    f_result = t;
                    continue;
                }
                JV::Int(v) => {
                    f_result += *v as f64;
                    continue;
                }
                JV::Bool(v) => {
                    f_result += f64::from(u8::from(*v));
                    continue;
                }
                _ => {}
            }
            if c != 0.0 && c.is_finite() {
                f_result += c;
            }
            result = py_add(&JV::Float(f_result), item)?;
            break;
        }
    }
    for item in &values[idx..] {
        result = py_add(&result, item)?;
    }
    Ok(result)
}

pub(super) fn sum(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    match arg(args, 0) {
        JV::Undef => Ok(JV::Undef),
        v => py_sum(&items(v)),
    }
}

pub(super) fn count(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    match arg(args, 0) {
        JV::Undef => Ok(JV::Int(0)),
        JV::Arr(a) => Ok(JV::Int(a.items.len() as i64)),
        JV::Str(s) => Ok(JV::Int(s.chars().count() as i64)),
        JV::Obj(o) => Ok(JV::Int(o.map.borrow().len() as i64)),
        other => Err(JErr::type_error(format!(
            "object of type '{}' has no len()",
            other.py_type_name()
        ))),
    }
}

fn py_gt(a: &JV, b: &JV) -> JResult<bool> {
    match (a, b) {
        (JV::Str(x), JV::Str(y)) => Ok(x > y),
        _ if (a.is_number() || matches!(a, JV::Bool(_)))
            && (b.is_number() || matches!(b, JV::Bool(_))) =>
        {
            let x = bool_num(a);
            let y = bool_num(b);
            Ok(num_cmp(&x, &y) == Some(std::cmp::Ordering::Greater))
        }
        _ => Err(JErr::type_error(format!(
            "'>' not supported between instances of '{}' and '{}'",
            a.py_type_name(),
            b.py_type_name()
        ))),
    }
}

fn bool_num(v: &JV) -> JV {
    match v {
        JV::Bool(b) => JV::Int(i64::from(*b)),
        other => other.clone(),
    }
}

fn extreme(args: &[JV], want_max: bool) -> JResult<JV> {
    let v = arg(args, 0);
    if v.is_undef() {
        return Ok(JV::Undef);
    }
    let list = items(v);
    let Some(first) = list.first() else {
        return Ok(JV::Undef);
    };
    let mut best = first.clone();
    for item in &list[1..] {
        let better = if want_max {
            py_gt(item, &best)?
        } else {
            py_gt(&best, item).map_err(|_| lt_error(item, &best))?
        };
        if better {
            best = item.clone();
        }
    }
    Ok(best)
}

fn lt_error(a: &JV, b: &JV) -> JErr {
    JErr::type_error(format!(
        "'<' not supported between instances of '{}' and '{}'",
        a.py_type_name(),
        b.py_type_name()
    ))
}

pub(super) fn max(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    extreme(args, true)
}

pub(super) fn min(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    extreme(args, false)
}

/// Python true division of a number by a positive count.
fn div_count(total: &JV, n: usize) -> JResult<JV> {
    match total {
        JV::Int(_) | JV::Big(_) => {
            let b = to_big(total);
            let r = true_div(&b, n as u32);
            if r.is_infinite() {
                return Err(JErr::py(
                    "OverflowError",
                    "integer division result too large for a float",
                ));
            }
            Ok(JV::Float(r))
        }
        JV::Float(f) => Ok(JV::Float(f / n as f64)),
        other => Err(unsupported("/", other, &JV::Int(n as i64))),
    }
}

pub(super) fn average(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let v = arg(args, 0);
    if v.is_undef() {
        return Ok(JV::Undef);
    }
    let list = items(v);
    if list.is_empty() {
        return Ok(JV::Undef);
    }
    let total = py_sum(&list)?;
    div_count(&total, list.len())
}

pub(super) fn number(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let v = arg(args, 0);
    match v {
        JV::Undef => Ok(JV::Undef),
        JV::Null => Err(JErr::code("T0410", -1)),
        JV::Bool(b) => Ok(JV::Int(i64::from(*b))),
        JV::Int(_) | JV::Big(_) | JV::Float(_) => Ok(v.clone()),
        JV::Str(s) => {
            let radix = if s.starts_with("0x") {
                Some(16)
            } else if s.starts_with("0B") {
                Some(2)
            } else if s.starts_with("0O") {
                Some(8)
            } else {
                None
            };
            if let Some(base) = radix {
                let rest = &s[2..];
                return parse_py_int(rest, base).map(from_big).ok_or_else(|| {
                    JErr::value_error(format!(
                        "invalid literal for int() with base {base}: {}",
                        drc_core::pystr::repr(rest)
                    ))
                });
            }
            match parse_py_float(s) {
                Some(f) => Ok(JV::Float(f)),
                None => Err(JErr::value_error(format!(
                    "could not convert string to float: {}",
                    drc_core::pystr::repr(s)
                ))),
            }
        }
        _ => Ok(JV::Undef),
    }
}

pub(super) fn floor(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    match arg(args, 0) {
        JV::Undef => Ok(JV::Undef),
        v => Ok(int_of_integral(to_f64(v)?.floor())),
    }
}

pub(super) fn ceil(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    match arg(args, 0) {
        JV::Undef => Ok(JV::Undef),
        v => Ok(int_of_integral(to_f64(v)?.ceil())),
    }
}

pub(super) fn abs(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    match arg(args, 0) {
        JV::Undef => Ok(JV::Undef),
        JV::Float(f) => Ok(JV::Float(f.abs())),
        JV::Int(i) => Ok(match i.checked_abs() {
            Some(a) => JV::Int(a),
            None => JV::Big(Arc::new(BigInt::from_i64(*i).abs())),
        }),
        JV::Big(b) => Ok(JV::Big(Arc::new(b.abs()))),
        JV::Bool(b) => Ok(JV::Int(i64::from(*b))),
        other => Err(JErr::type_error(format!(
            "int() argument must be a string, a bytes-like object or a real number, not '{}'",
            other.py_type_name()
        ))),
    }
}

pub(super) fn round(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (v, precision) = (arg(args, 0), arg(args, 1));
    let text = match v {
        JV::Undef => return Ok(JV::Undef),
        JV::Float(f) => drc_core::pyfloat::repr(*f),
        JV::Int(_) | JV::Big(_) => to_big(v).to_string(),
        JV::Bool(b) => if *b { "True" } else { "False" }.to_string(),
        other => other.py_str(),
    };
    let d = Dec::parse(&text)
        .ok_or_else(|| JErr::py("InvalidOperation", "[<class 'decimal.ConversionSyntax'>]"))?;
    match precision {
        JV::Undef => {
            let r = d.rescale(0, Rounding::HalfEven).to_int();
            let f = r.to_f64().ok_or_else(overflow_error)?;
            Ok(JV::Float(f))
        }
        JV::Int(_) | JV::Big(_) | JV::Bool(_) => {
            let n = match precision {
                JV::Bool(b) => i64::from(*b),
                _ => to_big(precision)
                    .to_i64()
                    .ok_or_else(crate::decimal::invalid_operation)?,
            };
            let q = d.quantize(n.saturating_neg(), Rounding::HalfEven, PREC)?;
            Ok(JV::Float(q.to_f64()))
        }
        _ => Err(JErr::type_error("optional arg must be an integer")),
    }
}

pub(super) fn sqrt(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let v = arg(args, 0);
    if v.is_undef() {
        return Ok(JV::Undef);
    }
    let f = to_f64(v)?;
    if f < 0.0 {
        return Err(JErr::new("D3060", 1, v.arg(), None, None));
    }
    Ok(JV::Float(f.sqrt()))
}

pub(super) fn power(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (base, exp) = (arg(args, 0), arg(args, 1));
    if base.is_undef() {
        return Ok(JV::Undef);
    }
    let x = to_f64(base)?;
    let y = to_f64(exp)?;
    if y == 0.0 || x == 1.0 {
        return Ok(JV::Float(1.0));
    }
    if x == 0.0 && y < 0.0 {
        return Err(JErr::py(
            "ZeroDivisionError",
            "0.0 cannot be raised to a negative power",
        ));
    }
    if x < 0.0 && y.is_finite() && y.fract() != 0.0 {
        return Err(JErr::type_error("must be real number, not complex"));
    }
    let r = x.powf(y);
    if r.is_infinite() && x.is_finite() && y.is_finite() {
        return Err(JErr::py(
            "OverflowError",
            "(34, 'Numerical result out of range')",
        ));
    }
    if !r.is_finite() {
        return Err(JErr::new("D3061", 1, base.arg(), exp.arg(), None));
    }
    Ok(JV::Float(r))
}

pub(super) fn random(ev: &Ev, _args: &[JV]) -> JResult<JV> {
    // xorshift64*; the reference uses Python's Mersenne Twister, so values differ.
    let mut x = ev.rng.get();
    x ^= x >> 12;
    x ^= x << 25;
    x ^= x >> 27;
    ev.rng.set(x);
    let r = x.wrapping_mul(0x2545_F491_4F6C_DD1D);
    Ok(JV::Float((r >> 11) as f64 / (1u64 << 53) as f64))
}

pub(super) fn boolean(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    Ok(match to_boolean(arg(args, 0)) {
        Some(b) => JV::Bool(b),
        None => JV::Undef,
    })
}

pub(super) fn not(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    Ok(match to_boolean(arg(args, 0)) {
        Some(b) => JV::Bool(!b),
        None => JV::Undef,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sum_matches_cpython() {
        assert!(matches!(
            py_sum(&[JV::Int(1), JV::Int(2)]).unwrap(),
            JV::Int(3)
        ));
        let r = py_sum(&[JV::Float(0.1), JV::Float(0.2), JV::Float(0.3)]).unwrap();
        assert!(matches!(r, JV::Float(f) if f == 0.6));
        let r = py_sum(&[JV::Int(i64::MAX), JV::Int(1)]).unwrap();
        assert!(matches!(r, JV::Big(b) if b.to_string() == "9223372036854775808"));
    }
}
