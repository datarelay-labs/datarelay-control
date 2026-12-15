//! The subset of Python's `decimal` module the reference implementation uses
//! (`$round`, `$formatNumber`, `$string` number formatting).
//!
//! A value is `(-1)^neg * coef * 10^exp` with `coef` a string of ASCII digits
//! without leading zeros (`"0"` for zero), exactly like `decimal.Decimal`'s
//! internal representation, so that exponents and digit tuples match.

use std::cmp::Ordering;

use crate::bigint::BigInt;
use crate::error::{JErr, JResult};

/// Default context precision.
pub(crate) const PREC: usize = 28;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[allow(clippy::enum_variant_names)]
pub(crate) enum Rounding {
    HalfUp,
    HalfDown,
    HalfEven,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct Dec {
    pub neg: bool,
    pub coef: String,
    pub exp: i64,
}

pub(crate) fn invalid_operation() -> JErr {
    JErr::py("InvalidOperation", "[<class 'decimal.InvalidOperation'>]")
}

fn strip_leading_zeros(s: &str) -> String {
    let t = s.trim_start_matches('0');
    if t.is_empty() {
        "0".to_string()
    } else {
        t.to_string()
    }
}

impl Dec {
    pub fn zero() -> Self {
        Dec {
            neg: false,
            coef: "0".into(),
            exp: 0,
        }
    }

    pub fn is_zero(&self) -> bool {
        self.coef == "0"
    }

    pub fn from_int(b: &BigInt) -> Self {
        let s = b.abs().to_string();
        Dec {
            neg: b.is_negative(),
            coef: s,
            exp: 0,
        }
    }

    pub fn from_i64(i: i64) -> Self {
        Self::from_int(&BigInt::from_i64(i))
    }

    /// `Decimal(string)` for the numeric strings produced by `repr`/`str` of numbers.
    pub fn parse(s: &str) -> Option<Self> {
        let s = s.trim();
        let (neg, rest) = match s.as_bytes().first() {
            Some(b'-') => (true, &s[1..]),
            Some(b'+') => (false, &s[1..]),
            _ => (false, s),
        };
        let (mantissa, exp_part) = match rest.find(['e', 'E']) {
            Some(i) => (&rest[..i], Some(&rest[i + 1..])),
            None => (rest, None),
        };
        let mut exp: i64 = match exp_part {
            Some(e) => e.parse().ok()?,
            None => 0,
        };
        let (int_part, frac_part) = match mantissa.find('.') {
            Some(i) => (&mantissa[..i], &mantissa[i + 1..]),
            None => (mantissa, ""),
        };
        if int_part.is_empty() && frac_part.is_empty() {
            return None;
        }
        if !int_part.bytes().all(|b| b.is_ascii_digit())
            || !frac_part.bytes().all(|b| b.is_ascii_digit())
        {
            return None;
        }
        exp -= frac_part.len() as i64;
        let coef = strip_leading_zeros(&format!("{int_part}{frac_part}"));
        Some(Dec { neg, coef, exp })
    }

    /// `Decimal.from_float` (exact binary value).
    pub fn from_f64(f: f64) -> Self {
        if f == 0.0 {
            return Dec {
                neg: f.is_sign_negative(),
                coef: "0".into(),
                exp: 0,
            };
        }
        let bits = f.to_bits();
        let neg = bits >> 63 == 1;
        let exp_bits = ((bits >> 52) & 0x7ff) as i64;
        let frac = bits & ((1u64 << 52) - 1);
        let (mut m, mut e) = if exp_bits == 0 {
            (frac, -1074i64)
        } else {
            (frac | (1u64 << 52), exp_bits - 1075)
        };
        while m & 1 == 0 {
            m >>= 1;
            e += 1;
        }
        let mut coef = BigInt::from_i128(i128::from(m));
        if e >= 0 {
            for _ in 0..e {
                coef = coef.mul_small(2);
            }
            Dec {
                neg,
                coef: coef.to_string(),
                exp: 0,
            }
        } else {
            for _ in 0..(-e) {
                coef = coef.mul_small(5);
            }
            Dec {
                neg,
                coef: coef.to_string(),
                exp: e,
            }
        }
    }

    /// `Decimal.adjusted()`.
    pub fn adjusted(&self) -> i64 {
        self.exp + self.coef.len() as i64 - 1
    }

    pub fn abs(&self) -> Self {
        Dec {
            neg: false,
            ..self.clone()
        }
    }

    /// Rounding decision for keeping `digits` leading digits of the coefficient:
    /// 1 rounds up, 0 exact, -1 rounds down.
    fn round_decision(&self, digits: usize, rounding: Rounding) -> i32 {
        let b = self.coef.as_bytes();
        let rest = &b[digits.min(b.len())..];
        let all_zero = rest.iter().all(|&c| c == b'0');
        let half_up = || {
            if rest.first().is_some_and(|&c| c >= b'5') {
                1
            } else if all_zero {
                0
            } else {
                -1
            }
        };
        let exactly_half = rest.first() == Some(&b'5') && rest[1..].iter().all(|&c| c == b'0');
        match rounding {
            Rounding::HalfUp => half_up(),
            Rounding::HalfDown => {
                if exactly_half {
                    -1
                } else {
                    half_up()
                }
            }
            Rounding::HalfEven => {
                if exactly_half
                    && (digits == 0 || matches!(b[digits - 1], b'0' | b'2' | b'4' | b'6' | b'8'))
                {
                    -1
                } else if exactly_half {
                    1
                } else {
                    half_up()
                }
            }
        }
    }

    /// `Decimal._rescale(exp, rounding)`.
    pub fn rescale(&self, exp: i64, rounding: Rounding) -> Self {
        if self.is_zero() {
            return Dec {
                neg: self.neg,
                coef: "0".into(),
                exp,
            };
        }
        if self.exp >= exp {
            let pad = (self.exp - exp) as usize;
            return Dec {
                neg: self.neg,
                coef: format!("{}{}", self.coef, "0".repeat(pad)),
                exp,
            };
        }
        let mut src = self.clone();
        let mut digits = src.coef.len() as i64 + src.exp - exp;
        if digits < 0 {
            src = Dec {
                neg: self.neg,
                coef: "1".into(),
                exp: exp - 1,
            };
            digits = 0;
        }
        let digits = digits as usize;
        let changed = src.round_decision(digits, rounding);
        let mut coeff = if digits == 0 {
            "0".to_string()
        } else {
            src.coef[..digits].to_string()
        };
        if changed == 1 {
            coeff = increment(&coeff);
        }
        Dec {
            neg: self.neg,
            coef: strip_leading_zeros(&coeff),
            exp,
        }
    }

    /// Context rounding (`Decimal._fix`) to `prec` digits.
    pub fn fix(self, prec: usize, rounding: Rounding) -> Self {
        if self.is_zero() || self.coef.len() <= prec {
            return self;
        }
        let exp_min = self.coef.len() as i64 + self.exp - prec as i64;
        let mut ans = self.rescale(exp_min, rounding);
        if ans.coef.len() > prec {
            ans.coef.pop();
            ans.exp += 1;
        }
        ans
    }

    /// `Decimal.quantize(Decimal((0, (1,), exp)))` in a context of precision `prec`.
    pub fn quantize(&self, exp: i64, rounding: Rounding, prec: usize) -> JResult<Self> {
        let etiny = -999_999 - prec as i64 + 1;
        if !(etiny..=999_999).contains(&exp) {
            return Err(invalid_operation());
        }
        let ans = self.rescale(exp, rounding);
        if ans.coef.len() > prec || ans.adjusted() > 999_999 {
            return Err(invalid_operation());
        }
        Ok(ans)
    }

    /// Exact product rounded to the default context.
    pub fn mul(&self, other: &Dec) -> Self {
        let a = BigInt::parse(&self.coef).unwrap_or_else(BigInt::zero);
        let b = BigInt::parse(&other.coef).unwrap_or_else(BigInt::zero);
        let coef = strip_leading_zeros(&a.mul(&b).to_string());
        Dec {
            neg: self.neg != other.neg,
            coef,
            exp: self.exp + other.exp,
        }
        .fix(PREC, Rounding::HalfEven)
    }

    /// Division by a small positive integer (`Decimal.__truediv__`).
    pub fn div_small(&self, d: u32) -> Self {
        let other_len = d.to_string().len() as i64;
        if self.is_zero() {
            return Dec {
                neg: self.neg,
                coef: "0".into(),
                exp: self.exp,
            };
        }
        let shift = other_len - self.coef.len() as i64 + PREC as i64 + 1;
        let mut exp = self.exp - shift;
        let op1 = BigInt::parse(&self.coef).unwrap_or_else(BigInt::zero);
        let (mut coeff, remainder) = if shift >= 0 {
            let scaled = BigInt::parse(&format!("{}{}", self.coef, "0".repeat(shift as usize)))
                .unwrap_or(op1);
            scaled.divmod_small(d)
        } else {
            // Not reached for the divisors used here (the dividend never has
            // more digits than the precision allows).
            let digits = self.coef[..(self.coef.len() as i64 + shift) as usize].to_string();
            let (q, r) = BigInt::parse(&digits)
                .unwrap_or_else(BigInt::zero)
                .divmod_small(d);
            (
                q,
                if r == 0
                    && self.coef[(self.coef.len() as i64 + shift) as usize..]
                        .bytes()
                        .all(|c| c == b'0')
                {
                    0
                } else {
                    1
                },
            )
        };
        if remainder != 0 {
            if coeff.divmod_small(5).1 == 0 {
                coeff = coeff.add_small(1);
            }
        } else {
            let ideal_exp = self.exp;
            while exp < ideal_exp && coeff.divmod_small(10).1 == 0 && !coeff.is_zero() {
                coeff = coeff.divmod_small(10).0;
                exp += 1;
            }
        }
        Dec {
            neg: self.neg,
            coef: strip_leading_zeros(&coeff.to_string()),
            exp,
        }
        .fix(PREC, Rounding::HalfEven)
    }

    /// `Decimal(10) ** n`.
    pub fn pow10(n: i64) -> Self {
        if n >= 0 {
            Dec {
                neg: false,
                coef: format!("1{}", "0".repeat(n as usize)),
                exp: 0,
            }
            .fix(PREC, Rounding::HalfEven)
        } else {
            Dec {
                neg: false,
                coef: "1".into(),
                exp: n,
            }
        }
    }

    /// Numeric comparison.
    pub fn cmp_num(&self, other: &Dec) -> Ordering {
        match (self.is_zero(), other.is_zero()) {
            (true, true) => return Ordering::Equal,
            (true, false) => {
                return if other.neg {
                    Ordering::Greater
                } else {
                    Ordering::Less
                };
            }
            (false, true) => {
                return if self.neg {
                    Ordering::Less
                } else {
                    Ordering::Greater
                };
            }
            _ => {}
        }
        if self.neg != other.neg {
            return if self.neg {
                Ordering::Less
            } else {
                Ordering::Greater
            };
        }
        let mag = match self.adjusted().cmp(&other.adjusted()) {
            Ordering::Equal => {
                let la = self.coef.len();
                let lb = other.coef.len();
                let n = la.max(lb);
                let a = format!("{}{}", self.coef, "0".repeat(n - la));
                let b = format!("{}{}", other.coef, "0".repeat(n - lb));
                a.cmp(&b)
            }
            o => o,
        };
        if self.neg { mag.reverse() } else { mag }
    }

    pub fn is_negative_nonzero(&self) -> bool {
        self.neg && !self.is_zero()
    }

    /// `int(d)` (truncation toward zero).
    pub fn to_int(&self) -> BigInt {
        let digits = if self.exp >= 0 {
            format!("{}{}", self.coef, "0".repeat(self.exp as usize))
        } else {
            let keep = self.coef.len() as i64 + self.exp;
            if keep <= 0 {
                "0".to_string()
            } else {
                self.coef[..keep as usize].to_string()
            }
        };
        let b = BigInt::parse(&digits).unwrap_or_else(BigInt::zero);
        if self.neg { b.negate() } else { b }
    }

    /// `str(Decimal)` (scientific notation as `Decimal.__str__`).
    pub fn to_sci_string(&self) -> String {
        let sign = if self.neg { "-" } else { "" };
        let leftdigits = self.exp + self.coef.len() as i64;
        let dotplace = if self.exp <= 0 && leftdigits > -6 {
            leftdigits
        } else {
            1
        };
        let len = self.coef.len() as i64;
        let (intpart, fracpart) = if dotplace <= 0 {
            (
                "0".to_string(),
                format!(".{}{}", "0".repeat((-dotplace) as usize), self.coef),
            )
        } else if dotplace >= len {
            (
                format!("{}{}", self.coef, "0".repeat((dotplace - len) as usize)),
                String::new(),
            )
        } else {
            (
                self.coef[..dotplace as usize].to_string(),
                format!(".{}", &self.coef[dotplace as usize..]),
            )
        };
        let exp = if leftdigits == dotplace {
            String::new()
        } else {
            format!("E{:+}", leftdigits - dotplace)
        };
        format!("{sign}{intpart}{fracpart}{exp}")
    }

    /// `float(Decimal)`.
    pub fn to_f64(&self) -> f64 {
        let s = format!(
            "{}{}e{}",
            if self.neg { "-" } else { "" },
            self.coef,
            self.exp
        );
        s.parse::<f64>().unwrap_or(f64::NAN)
    }

    /// `Decimal.normalize(context)`: round to `prec` then strip trailing zeros.
    pub fn normalize(&self, prec: usize, rounding: Rounding) -> Self {
        let mut d = self.clone().fix(prec, rounding);
        if d.is_zero() {
            return Dec {
                neg: d.neg,
                coef: "0".into(),
                exp: 0,
            };
        }
        while d.coef.len() > 1 && d.coef.ends_with('0') {
            d.coef.pop();
            d.exp += 1;
        }
        d
    }
}

fn increment(digits: &str) -> String {
    let mut b: Vec<u8> = digits.bytes().collect();
    let mut i = b.len();
    loop {
        if i == 0 {
            b.insert(0, b'1');
            break;
        }
        i -= 1;
        if b[i] == b'9' {
            b[i] = b'0';
        } else {
            b[i] += 1;
            break;
        }
    }
    String::from_utf8(b).unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn d(s: &str) -> Dec {
        Dec::parse(s).unwrap()
    }

    #[test]
    fn sci_string_matches_python() {
        assert_eq!(d("1E+21").to_sci_string(), "1E+21");
        assert_eq!(d("1e-07").to_sci_string(), "1E-7");
        assert_eq!(d("0.1").to_sci_string(), "0.1");
        assert_eq!(d("123.4500").to_sci_string(), "123.4500");
        assert_eq!(d("0.000001").to_sci_string(), "0.000001");
        assert_eq!(d("1.5e-07").to_sci_string(), "1.5E-7");
    }

    #[test]
    fn from_float_is_exact() {
        assert_eq!(Dec::from_f64(0.5), d("0.5"));
        assert_eq!(Dec::from_f64(100.0), d("100"));
        assert_eq!(
            Dec::from_f64(0.1).coef,
            "1000000000000000055511151231257827021181583404541015625"
        );
    }

    #[test]
    fn quantize_rounding() {
        assert_eq!(
            d("2.675").quantize(-2, Rounding::HalfEven, PREC).unwrap(),
            d("2.68")
        );
        assert_eq!(
            d("2.665").quantize(-2, Rounding::HalfEven, PREC).unwrap(),
            d("2.66")
        );
        assert_eq!(
            d("2.5").quantize(0, Rounding::HalfEven, PREC).unwrap(),
            d("2")
        );
        assert_eq!(
            d("-2.5").quantize(0, Rounding::HalfDown, PREC).unwrap(),
            d("-2")
        );
        assert_eq!(
            d("0.05").quantize(-1, Rounding::HalfUp, PREC).unwrap(),
            d("0.1")
        );
        assert!(d("1e30").quantize(0, Rounding::HalfEven, PREC).is_err());
    }

    #[test]
    fn division_and_powers() {
        assert_eq!(d("12345").div_small(10), d("1234.5"));
        assert_eq!(d("100").div_small(10).to_sci_string(), "10");
        assert_eq!(Dec::pow10(-3), d("0.001"));
        assert_eq!(d("1.5").mul(&d("100")).to_sci_string(), "150.0");
    }
}
