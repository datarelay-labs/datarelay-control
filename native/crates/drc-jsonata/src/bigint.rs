//! Minimal arbitrary-precision integers.
//!
//! The reference implementation runs on Python, whose `int` is unbounded.
//! JSONata itself only needs a handful of exact operations on such values:
//! parsing/printing, conversion from and to `f64`, addition (for `$sum`),
//! comparison and division by a small divisor (radix conversion, averages).

use std::cmp::Ordering;

const BASE: u64 = 1_000_000_000;
const BASE_DIGITS: usize = 9;

/// Signed integer of arbitrary size (magnitude in little-endian base 10^9 limbs).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BigInt {
    neg: bool,
    mag: Vec<u32>,
}

impl BigInt {
    #[must_use]
    pub fn zero() -> Self {
        Self {
            neg: false,
            mag: Vec::new(),
        }
    }

    fn normalize(mut self) -> Self {
        while self.mag.last() == Some(&0) {
            self.mag.pop();
        }
        if self.mag.is_empty() {
            self.neg = false;
        }
        self
    }

    #[must_use]
    pub fn from_i128(v: i128) -> Self {
        let neg = v < 0;
        let mut m = v.unsigned_abs();
        let mut mag = Vec::new();
        while m > 0 {
            mag.push((m % u128::from(BASE)) as u32);
            m /= u128::from(BASE);
        }
        Self { neg, mag }.normalize()
    }

    #[must_use]
    pub fn from_i64(v: i64) -> Self {
        Self::from_i128(i128::from(v))
    }

    /// Parse optional sign followed by ASCII decimal digits.
    #[must_use]
    pub fn parse(s: &str) -> Option<Self> {
        let (neg, digits) = match s.as_bytes().first() {
            Some(b'-') => (true, &s[1..]),
            Some(b'+') => (false, &s[1..]),
            _ => (false, s),
        };
        if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        let bytes = digits.as_bytes();
        let mut mag = Vec::with_capacity(bytes.len() / BASE_DIGITS + 1);
        let mut end = bytes.len();
        while end > 0 {
            let start = end.saturating_sub(BASE_DIGITS);
            let mut limb = 0u32;
            for b in &bytes[start..end] {
                limb = limb * 10 + u32::from(b - b'0');
            }
            mag.push(limb);
            end = start;
        }
        Some(Self { neg, mag }.normalize())
    }

    #[must_use]
    pub fn is_zero(&self) -> bool {
        self.mag.is_empty()
    }

    #[must_use]
    pub fn is_negative(&self) -> bool {
        self.neg
    }

    #[must_use]
    pub fn abs(&self) -> Self {
        Self {
            neg: false,
            mag: self.mag.clone(),
        }
    }

    #[must_use]
    pub fn negate(&self) -> Self {
        Self {
            neg: !self.neg,
            mag: self.mag.clone(),
        }
        .normalize()
    }

    /// The value as `i64` when it fits.
    #[must_use]
    pub fn to_i64(&self) -> Option<i64> {
        if self.mag.len() > 3 {
            return None;
        }
        let mut v: i128 = 0;
        for limb in self.mag.iter().rev() {
            v = v * i128::from(BASE) + i128::from(*limb);
        }
        if self.neg {
            v = -v;
        }
        i64::try_from(v).ok()
    }

    /// Exact value of an integral finite `f64` (Python `int(float)`).
    #[must_use]
    pub fn from_f64_integral(f: f64) -> Self {
        debug_assert!(f.is_finite() && f.fract() == 0.0);
        if f == 0.0 {
            return Self::zero();
        }
        let bits = f.to_bits();
        let neg = (bits >> 63) != 0;
        let exp_bits = ((bits >> 52) & 0x7ff) as i64;
        let frac = bits & ((1u64 << 52) - 1);
        let (mant, exp) = if exp_bits == 0 {
            (frac, -1074)
        } else {
            (frac | (1u64 << 52), exp_bits - 1075)
        };
        let mut value = if exp >= 0 {
            let mut v = Self::from_i128(i128::from(mant));
            let mut e = exp;
            while e > 0 {
                let step = e.min(29);
                v = v.mul_small(1u32 << step);
                e -= step;
            }
            v
        } else {
            Self::from_i128(i128::from(mant >> (-exp).min(63)))
        };
        value.neg = neg;
        value.normalize()
    }

    /// Correctly rounded conversion to `f64` (Python `float(int)`); `None` on overflow.
    #[must_use]
    pub fn to_f64(&self) -> Option<f64> {
        let f: f64 = self.to_string().parse().ok()?;
        if f.is_finite() { Some(f) } else { None }
    }

    #[must_use]
    pub fn mul_small(&self, m: u32) -> Self {
        let mut carry = 0u64;
        let mut mag = Vec::with_capacity(self.mag.len() + 1);
        for limb in &self.mag {
            let v = u64::from(*limb) * u64::from(m) + carry;
            mag.push((v % BASE) as u32);
            carry = v / BASE;
        }
        while carry > 0 {
            mag.push((carry % BASE) as u32);
            carry /= BASE;
        }
        Self { neg: self.neg, mag }.normalize()
    }

    #[must_use]
    pub fn mul(&self, other: &Self) -> Self {
        if self.is_zero() || other.is_zero() {
            return Self::zero();
        }
        let mut acc = vec![0u64; self.mag.len() + other.mag.len() + 1];
        for (i, a) in self.mag.iter().enumerate() {
            let mut carry = 0u64;
            for (j, b) in other.mag.iter().enumerate() {
                let v = acc[i + j] + u64::from(*a) * u64::from(*b) + carry;
                acc[i + j] = v % BASE;
                carry = v / BASE;
            }
            let mut k = i + other.mag.len();
            while carry > 0 {
                let v = acc[k] + carry;
                acc[k] = v % BASE;
                carry = v / BASE;
                k += 1;
            }
        }
        Self {
            neg: self.neg != other.neg,
            mag: acc.into_iter().map(|v| v as u32).collect(),
        }
        .normalize()
    }

    #[must_use]
    pub fn add_small(&self, a: u32) -> Self {
        self.add(&Self::from_i64(i64::from(a)))
    }

    /// Divide the magnitude by `d`, returning (quotient with this sign, remainder of magnitude).
    #[must_use]
    pub fn divmod_small(&self, d: u32) -> (Self, u32) {
        let mut rem = 0u64;
        let mut mag = vec![0u32; self.mag.len()];
        for i in (0..self.mag.len()).rev() {
            let cur = rem * BASE + u64::from(self.mag[i]);
            mag[i] = (cur / u64::from(d)) as u32;
            rem = cur % u64::from(d);
        }
        (Self { neg: self.neg, mag }.normalize(), rem as u32)
    }

    fn cmp_mag(a: &[u32], b: &[u32]) -> Ordering {
        if a.len() != b.len() {
            return a.len().cmp(&b.len());
        }
        for i in (0..a.len()).rev() {
            match a[i].cmp(&b[i]) {
                Ordering::Equal => {}
                o => return o,
            }
        }
        Ordering::Equal
    }

    fn add_mag(a: &[u32], b: &[u32]) -> Vec<u32> {
        let mut out = Vec::with_capacity(a.len().max(b.len()) + 1);
        let mut carry = 0u64;
        for i in 0..a.len().max(b.len()) {
            let v = u64::from(*a.get(i).unwrap_or(&0)) + u64::from(*b.get(i).unwrap_or(&0)) + carry;
            out.push((v % BASE) as u32);
            carry = v / BASE;
        }
        if carry > 0 {
            out.push(carry as u32);
        }
        out
    }

    /// `a - b` for magnitudes with `a >= b`.
    fn sub_mag(a: &[u32], b: &[u32]) -> Vec<u32> {
        let mut out = Vec::with_capacity(a.len());
        let mut borrow = 0i64;
        for (i, &digit) in a.iter().enumerate() {
            let mut v = i64::from(digit) - i64::from(*b.get(i).unwrap_or(&0)) - borrow;
            if v < 0 {
                v += BASE as i64;
                borrow = 1;
            } else {
                borrow = 0;
            }
            out.push(v as u32);
        }
        out
    }

    #[must_use]
    pub fn add(&self, other: &Self) -> Self {
        if self.neg == other.neg {
            return Self {
                neg: self.neg,
                mag: Self::add_mag(&self.mag, &other.mag),
            }
            .normalize();
        }
        match Self::cmp_mag(&self.mag, &other.mag) {
            Ordering::Equal => Self::zero(),
            Ordering::Greater => Self {
                neg: self.neg,
                mag: Self::sub_mag(&self.mag, &other.mag),
            }
            .normalize(),
            Ordering::Less => Self {
                neg: other.neg,
                mag: Self::sub_mag(&other.mag, &self.mag),
            }
            .normalize(),
        }
    }

    #[must_use]
    pub fn sub(&self, other: &Self) -> Self {
        self.add(&other.negate())
    }

    /// Number of decimal digits of the magnitude (1 for zero).
    #[must_use]
    pub fn digit_count(&self) -> usize {
        match self.mag.last() {
            None => 1,
            Some(top) => (self.mag.len() - 1) * BASE_DIGITS + top.to_string().len(),
        }
    }
}

impl Ord for BigInt {
    fn cmp(&self, other: &Self) -> Ordering {
        match (self.neg, other.neg) {
            (false, true) => Ordering::Greater,
            (true, false) => Ordering::Less,
            (false, false) => Self::cmp_mag(&self.mag, &other.mag),
            (true, true) => Self::cmp_mag(&other.mag, &self.mag),
        }
    }
}

impl PartialOrd for BigInt {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl std::fmt::Display for BigInt {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if self.mag.is_empty() {
            return f.write_str("0");
        }
        let mut s = String::with_capacity(self.mag.len() * BASE_DIGITS + 1);
        if self.neg {
            s.push('-');
        }
        let top = self.mag.len() - 1;
        s.push_str(&self.mag[top].to_string());
        for limb in self.mag[..top].iter().rev() {
            s.push_str(&format!("{limb:09}"));
        }
        f.write_str(&s)
    }
}

/// Correctly rounded `a / b` for integers (Python `int / int` true division).
#[must_use]
pub fn true_div(a: &BigInt, b: u32) -> f64 {
    if b == 0 {
        return f64::NAN;
    }
    // Produce at least 40 significant decimal digits of the quotient plus a sticky digit,
    // which makes the decimal-to-binary rounding of the parser exact.
    let digits = a.digit_count();
    let scale = 45usize.saturating_sub(digits.saturating_sub(10));
    let mut scaled = a.abs();
    for _ in 0..scale {
        scaled = scaled.mul_small(10);
    }
    let (q, rem) = scaled.divmod_small(b);
    let mut text = q.to_string();
    if rem != 0 {
        text.push('1');
    } else {
        text.push('0');
    }
    let exp = -(scale as i64) - 1;
    let parsed: f64 = format!("{text}e{exp}").parse().unwrap_or(f64::INFINITY);
    if a.is_negative() { -parsed } else { parsed }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn round_trips_text() {
        for s in [
            "0",
            "1",
            "-1",
            "999999999",
            "1000000000",
            "-123456789012345678901234567890",
        ] {
            assert_eq!(BigInt::parse(s).unwrap().to_string(), s);
        }
        assert_eq!(BigInt::parse("-0").unwrap().to_string(), "0");
    }

    #[test]
    fn exact_float_conversion() {
        assert_eq!(
            BigInt::from_f64_integral(1e21).to_string(),
            "1000000000000000000000"
        );
        assert_eq!(
            BigInt::from_f64_integral(2f64.powi(70)).to_string(),
            "1180591620717411303424"
        );
        assert_eq!(BigInt::from_f64_integral(-12345.0).to_string(), "-12345");
        assert_eq!(
            BigInt::from_f64_integral(1e300).to_string().len(),
            301,
            "1e300 is a 301 digit integer"
        );
    }

    #[test]
    fn arithmetic() {
        let a = BigInt::parse("18446744073709551616").unwrap();
        let b = BigInt::parse("-18446744073709551617").unwrap();
        assert_eq!(a.add(&b).to_string(), "-1");
        assert_eq!(a.sub(&b).to_string(), "36893488147419103233");
        assert_eq!(
            a.mul(&b).to_string(),
            "-340282366920938463481821351505477763072"
        );
        assert_eq!(a.divmod_small(16).0.to_string(), "1152921504606846976");
        assert!(a > b);
        assert_eq!(BigInt::from_i64(i64::MIN).to_i64(), Some(i64::MIN));
    }

    #[test]
    fn true_division_is_correctly_rounded() {
        assert_eq!(true_div(&BigInt::from_i64(1), 3), 1.0 / 3.0);
        assert_eq!(true_div(&BigInt::from_i64(10), 4), 2.5);
        let big = BigInt::parse("9007199254740993").unwrap();
        assert_eq!(true_div(&big, 1), 9_007_199_254_740_992.0);
    }
}
