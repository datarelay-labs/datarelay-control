//! Python numeric tower: arbitrary-precision `int` and IEEE `float` with
//! CPython's conversion, rounding, division and comparison rules.

use std::cmp::Ordering;
use std::str::FromStr;
use std::sync::Arc;

use drc_core::Value;
use num_bigint::{BigInt, BigUint, Sign};
use num_integer::Integer;
use num_traits::{FromPrimitive, One, Signed, ToPrimitive, Zero};

use super::{RResult, Raise};

/// A Python number.
#[derive(Debug, Clone, PartialEq)]
pub enum Num {
    Int(BigInt),
    Float(f64),
}

impl Num {
    /// The number held by an `int` or `float` value (`bool` excluded).
    #[must_use]
    pub fn from_value(value: &Value) -> Option<Self> {
        match value {
            Value::Int(i) => Some(Self::Int(BigInt::from(*i))),
            Value::BigInt(digits) => BigInt::from_str(digits).ok().map(Self::Int),
            Value::Float(f) => Some(Self::Float(*f)),
            _ => None,
        }
    }

    /// Back to a [`Value`] (`int` outside the `i64` range becomes `BigInt`).
    #[must_use]
    pub fn into_value(self) -> Value {
        match self {
            Self::Int(i) => int_value(&i),
            Self::Float(f) => Value::Float(f),
        }
    }

    #[must_use]
    pub fn is_zero(&self) -> bool {
        match self {
            Self::Int(i) => i.is_zero(),
            Self::Float(f) => *f == 0.0,
        }
    }
}

/// An exact integer as a [`Value`].
#[must_use]
pub fn int_value(i: &BigInt) -> Value {
    match i.to_i64() {
        Some(small) => Value::Int(small),
        None => Value::BigInt(Arc::from(i.to_string())),
    }
}

/// Exact integer of an integral `float`.
#[must_use]
pub fn float_to_int(f: f64) -> BigInt {
    BigInt::from_f64(f).unwrap_or_default()
}

fn pow2(k: i64) -> f64 {
    if k >= -1022 {
        f64::from_bits(((k + 1023) as u64) << 52)
    } else {
        f64::from_bits(1u64 << (k + 1074))
    }
}

/// `x * 2**k`, exact whenever the result is representable.
fn ldexp(mut x: f64, mut k: i64) -> f64 {
    while k > 1000 {
        x *= pow2(1000);
        k -= 1000;
    }
    while k < -1000 {
        x *= pow2(-1000);
        k += 1000;
    }
    x * pow2(k)
}

/// Round `(q + sticky) * 2**exp2` to the nearest double (ties to even),
/// where `sticky` marks a non-zero remainder below the last bit of `q`.
/// `None` on overflow. Callers keep at least two spare bits in `q` whenever
/// `sticky` is set.
fn round_to_f64(q: &BigUint, sticky: bool, exp2: i64) -> Option<f64> {
    if q.is_zero() {
        return Some(0.0);
    }
    let n = i64::try_from(q.bits()).ok()?;
    let e = n - 1 + exp2;
    if e >= 1024 {
        return None;
    }
    let precision = if e >= -1022 { 53 } else { e + 1075 };
    let drop = n - precision;
    let (kept, shift) = if drop <= 0 {
        (q.to_u64()?, exp2)
    } else {
        let drop_u = u64::try_from(drop).ok()?;
        let kept = q >> drop_u;
        let rem = q - (&kept << drop_u);
        let half = BigUint::one() << (drop_u - 1);
        let kept_odd = kept.bit(0);
        let mut kept = kept.to_u64()?;
        let round_up = match rem.cmp(&half) {
            Ordering::Greater => true,
            Ordering::Equal => sticky || kept_odd,
            Ordering::Less => false,
        };
        if round_up {
            kept += 1;
        }
        (kept, exp2 + drop)
    };
    let value = ldexp(kept as f64, shift);
    value.is_finite().then_some(value)
}

/// `float(i)`: round half to even, `OverflowError` when out of range.
pub fn int_to_f64(i: &BigInt) -> RResult<f64> {
    let magnitude = round_to_f64(i.magnitude(), false, 0)
        .ok_or_else(|| Raise::overflow("int too large to convert to float"))?;
    Ok(if i.is_negative() {
        -magnitude
    } else {
        magnitude
    })
}

fn to_f64(n: &Num) -> RResult<f64> {
    match n {
        Num::Int(i) => int_to_f64(i),
        Num::Float(f) => Ok(*f),
    }
}

pub fn add(a: &Num, b: &Num) -> RResult<Num> {
    Ok(match (a, b) {
        (Num::Int(x), Num::Int(y)) => Num::Int(x + y),
        _ => Num::Float(to_f64(a)? + to_f64(b)?),
    })
}

pub fn sub(a: &Num, b: &Num) -> RResult<Num> {
    Ok(match (a, b) {
        (Num::Int(x), Num::Int(y)) => Num::Int(x - y),
        _ => Num::Float(to_f64(a)? - to_f64(b)?),
    })
}

pub fn mul(a: &Num, b: &Num) -> RResult<Num> {
    Ok(match (a, b) {
        (Num::Int(x), Num::Int(y)) => Num::Int(x * y),
        _ => Num::Float(to_f64(a)? * to_f64(b)?),
    })
}

#[must_use]
pub fn neg(a: &Num) -> Num {
    match a {
        Num::Int(x) => Num::Int(-x),
        Num::Float(f) => Num::Float(-f),
    }
}

/// `a / b` for a non-zero `b`.
pub fn true_div(a: &Num, b: &Num) -> RResult<Num> {
    match (a, b) {
        (Num::Int(x), Num::Int(y)) => int_true_div(x, y).map(Num::Float),
        _ => Ok(Num::Float(to_f64(a)? / to_f64(b)?)),
    }
}

/// Correctly rounded `int / int` (CPython `long_true_divide`).
fn int_true_div(a: &BigInt, b: &BigInt) -> RResult<f64> {
    let negate = a.is_negative() != b.is_negative();
    let signed = |v: f64| if negate { -v } else { v };
    if a.is_zero() {
        return Ok(signed(0.0));
    }
    let (am, bm) = (a.magnitude(), b.magnitude());
    let limit = BigUint::one() << 53u32;
    if am <= &limit && bm <= &limit {
        let (x, y) = (am.to_f64().unwrap_or(0.0), bm.to_f64().unwrap_or(1.0));
        return Ok(signed(x / y));
    }
    let a_bits = i64::try_from(am.bits()).unwrap_or(i64::MAX);
    let b_bits = i64::try_from(bm.bits()).unwrap_or(i64::MAX);
    let shift = (55 + b_bits - a_bits).max(0);
    let numerator = am << u64::try_from(shift).unwrap_or(0);
    let (q, r) = numerator.div_rem(bm);
    round_to_f64(&q, !r.is_zero(), -shift)
        .map(signed)
        .ok_or_else(|| Raise::overflow("integer division result too large for a float"))
}

/// `a % b` for a non-zero `b`.
pub fn modulo(a: &Num, b: &Num) -> RResult<Num> {
    match (a, b) {
        (Num::Int(x), Num::Int(y)) => Ok(Num::Int(x.mod_floor(y))),
        _ => {
            let (x, y) = (to_f64(a)?, to_f64(b)?);
            let mut m = x % y;
            if m != 0.0 {
                if (y < 0.0) != (m < 0.0) {
                    m += y;
                }
            } else {
                m = 0.0f64.copysign(y);
            }
            Ok(Num::Float(m))
        }
    }
}

/// `a // b` for non-zero integers.
#[must_use]
pub fn floor_div_int(a: &BigInt, b: &BigInt) -> BigInt {
    a.div_floor(b)
}

/// Exact comparison of an integer with a float (`None` for NaN).
fn cmp_int_float(i: &BigInt, f: f64) -> Option<Ordering> {
    if f.is_nan() {
        return None;
    }
    if f.is_infinite() {
        return Some(if f > 0.0 {
            Ordering::Less
        } else {
            Ordering::Greater
        });
    }
    let floor = f.floor();
    let fl = float_to_int(floor);
    Some(match i.cmp(&fl) {
        Ordering::Less => Ordering::Less,
        Ordering::Greater => Ordering::Greater,
        Ordering::Equal => {
            if f == floor {
                Ordering::Equal
            } else {
                Ordering::Less
            }
        }
    })
}

/// Python ordering of two numbers (`None` when either is NaN).
#[must_use]
pub fn cmp(a: &Num, b: &Num) -> Option<Ordering> {
    match (a, b) {
        (Num::Int(x), Num::Int(y)) => Some(x.cmp(y)),
        (Num::Float(x), Num::Float(y)) => x.partial_cmp(y),
        (Num::Int(x), Num::Float(y)) => cmp_int_float(x, *y),
        (Num::Float(x), Num::Int(y)) => cmp_int_float(y, *x).map(Ordering::reverse),
    }
}

/// Python `==` of two numbers.
#[must_use]
pub fn eq(a: &Num, b: &Num) -> bool {
    cmp(a, b) == Some(Ordering::Equal)
}

/// Sign helper used by tests and callers that need it.
#[must_use]
pub fn is_negative(i: &BigInt) -> bool {
    i.sign() == Sign::Minus
}

#[cfg(test)]
mod tests {
    use super::*;

    fn int(s: &str) -> Num {
        Num::Int(BigInt::from_str(s).unwrap())
    }

    fn float(n: &Num) -> f64 {
        match n {
            Num::Float(f) => *f,
            Num::Int(_) => panic!("expected float"),
        }
    }

    #[test]
    fn int_to_float_rounds_half_even() {
        assert_eq!(
            int_to_f64(&BigInt::from_str("9007199254740993").unwrap()).unwrap(),
            9_007_199_254_740_992.0
        );
        assert_eq!(
            int_to_f64(&BigInt::from_str("9007199254740995").unwrap()).unwrap(),
            9_007_199_254_740_996.0
        );
        assert_eq!(int_to_f64(&BigInt::from(-3)).unwrap(), -3.0);
        let huge = BigInt::from(10).pow(400);
        assert_eq!(
            int_to_f64(&huge).unwrap_err().message,
            "int too large to convert to float"
        );
        let max = float_to_int(f64::MAX);
        assert_eq!(int_to_f64(&max).unwrap(), f64::MAX);
    }

    #[test]
    fn true_division_is_correctly_rounded() {
        assert_eq!(float(&true_div(&int("1"), &int("3")).unwrap()), 1.0 / 3.0);
        assert_eq!(
            float(&true_div(&int("0"), &int("-5")).unwrap()).to_bits(),
            (-0.0f64).to_bits()
        );
        let a = int("123456789012345678901234567890");
        let b = int("987654321987654321");
        assert_eq!(float(&true_div(&a, &b).unwrap()), 124_999_998_748.437_5);
        let big = Num::Int(BigInt::from(10).pow(400));
        assert_eq!(
            true_div(&big, &int("1")).unwrap_err().message,
            "integer division result too large for a float"
        );
        let tiny = true_div(&int("1"), &Num::Int(BigInt::from(10).pow(320))).unwrap();
        assert_eq!(float(&tiny), 1e-320);
        let zero = true_div(&int("1"), &Num::Int(BigInt::from(10).pow(400))).unwrap();
        assert_eq!(float(&zero), 0.0);
    }

    #[test]
    fn modulo_follows_python() {
        assert_eq!(modulo(&int("-7"), &int("3")).unwrap(), int("2"));
        assert_eq!(modulo(&int("7"), &int("-3")).unwrap(), int("-2"));
        assert_eq!(float(&modulo(&Num::Float(-7.5), &int("2")).unwrap()), 0.5);
        assert_eq!(
            float(&modulo(&Num::Float(6.0), &Num::Float(-3.0)).unwrap()).to_bits(),
            (-0.0f64).to_bits()
        );
    }

    #[test]
    fn comparisons_are_exact() {
        let big = int("9007199254740993");
        assert_eq!(
            cmp(&big, &Num::Float(9_007_199_254_740_992.0)),
            Some(Ordering::Greater)
        );
        assert_eq!(cmp(&int("2"), &Num::Float(2.5)), Some(Ordering::Less));
        assert_eq!(cmp(&int("-3"), &Num::Float(-2.5)), Some(Ordering::Less));
        assert_eq!(cmp(&int("3"), &Num::Float(f64::NAN)), None);
        assert_eq!(
            cmp(
                &Num::Float(f64::INFINITY),
                &Num::Int(BigInt::from(10).pow(400))
            ),
            Some(Ordering::Greater)
        );
        assert!(eq(&int("1"), &Num::Float(1.0)));
    }

    #[test]
    fn values_round_trip() {
        assert_eq!(
            int("18446744073709551616").into_value(),
            Value::BigInt("18446744073709551616".into())
        );
        assert_eq!(int("-5").into_value(), Value::Int(-5));
        assert_eq!(
            Num::from_value(&Value::BigInt("-99999999999999999999".into())),
            Some(int("-99999999999999999999"))
        );
    }
}
