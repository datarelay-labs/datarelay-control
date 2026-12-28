//! Integer pictures and date/time functions (port of `jsonata.datetimeutils`
//! and of the `$toMillis`/`$fromMillis`/`$now`/`$millis` built-ins).
//!
//! Timestamps go through the same float arithmetic as CPython's `datetime`
//! module (`fromtimestamp` rounding, `timestamp()` true division), so the
//! millisecond results match the reference implementation bit for bit.

use std::collections::HashMap;
use std::sync::LazyLock;

use super::{arg, casefold, decimal_value, is_digit, parse_py_float, py_int, upper};
use crate::bigint::BigInt;
use crate::error::{JErr, JResult};
use crate::eval::Ev;
use crate::number;
use crate::regex::JRegex;
use crate::value::JV;

const ERR_SEQUENCE_UNSUPPORTED: &str = "Formatting or parsing an integer as a sequence starting with %s is not supported by this implementation";
const ERR_DIFF_DECIMAL_GROUP: &str =
    "In a decimal digit pattern, all digits must be from the same decimal group";
const ERR_NO_CLOSING_BRACKET: &str = "No matching closing bracket ']' in date/time picture string";
const ERR_INVALID_NAME_MODIFIER: &str = "The 'name' modifier can only be applied to months and days in the date/time picture string, not %s";
const ERR_TIMEZONE_FORMAT: &str =
    "The timezone integer format specifier cannot have more than four digits";
const ERR_MISSING_FORMAT: &str =
    "The date/time picture string is missing specifiers required to parse the timestamp";

/// Python's default recursion budget left for `_decimal_to_roman`.
const ROMAN_RECURSION_LIMIT: u64 = 9986;

fn runtime_error(msg: &str) -> JErr {
    JErr::py("RuntimeError", msg)
}

fn index_error(msg: &str) -> JErr {
    JErr::py("IndexError", msg)
}

fn key_error(key: &str) -> JErr {
    JErr::py("KeyError", drc_core::pystr::repr(key))
}

fn overflow(msg: &str) -> JErr {
    JErr::py("OverflowError", msg)
}

fn int_too_large() -> JErr {
    overflow("int too large to convert to float")
}

/// Python `int(s)` for a string.
fn py_int_str(s: &str) -> JResult<BigInt> {
    super::py_int_from_str(s)
}

fn big_to_i128(b: &BigInt) -> i128 {
    match b.to_i64() {
        Some(v) => i128::from(v),
        // Far outside any value the datetime constructor accepts.
        None => {
            if b.is_negative() {
                -(1i128 << 100)
            } else {
                1i128 << 100
            }
        }
    }
}

/// Normalized Python slice bound.
fn py_bound(i: i64, len: usize) -> usize {
    if i < 0 {
        let j = i + len as i64;
        if j < 0 { 0 } else { j as usize }
    } else {
        (i as usize).min(len)
    }
}

fn py_slice(chars: &[char], start: i64, end: i64) -> String {
    let (s, e) = (py_bound(start, chars.len()), py_bound(end, chars.len()));
    if s >= e {
        String::new()
    } else {
        chars[s..e].iter().collect()
    }
}

fn is_space(c: char) -> bool {
    drc_core::pystr::is_space(c)
}

// ---------------------------------------------------------------------------
// Integer pictures
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Primary {
    Decimal,
    Letters,
    Roman,
    Words,
    Sequence,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Case {
    Upper,
    Lower,
    Title,
}

#[derive(Debug, Clone)]
struct IntFormat {
    primary: Primary,
    case: Case,
    ordinal: bool,
    zero_code: u32,
    mandatory: i64,
    optional: i64,
    regular: bool,
    /// `(position, character)` grouping separators.
    seps: Vec<(i64, char)>,
}

impl IntFormat {
    fn new() -> Self {
        Self {
            primary: Primary::Decimal,
            case: Case::Lower,
            ordinal: false,
            zero_code: 0,
            mandatory: 0,
            optional: 0,
            regular: false,
            seps: Vec::new(),
        }
    }
}

const DECIMAL_GROUPS: [u32; 37] = [
    0x30, 0x0660, 0x06F0, 0x07C0, 0x0966, 0x09E6, 0x0A66, 0x0AE6, 0x0B66, 0x0BE6, 0x0C66, 0x0CE6,
    0x0D66, 0x0DE6, 0x0E50, 0x0ED0, 0x0F20, 0x1040, 0x1090, 0x17E0, 0x1810, 0x1946, 0x19D0, 0x1A80,
    0x1A90, 0x1B50, 0x1BB0, 0x1C40, 0x1C50, 0xA620, 0xA8D0, 0xA900, 0xA9D0, 0xA9F0, 0xAA50, 0xABF0,
    0xFF10,
];

fn gcd(a: i64, b: i64) -> i64 {
    let (mut a, mut b) = (a.abs(), b.abs());
    while b != 0 {
        (a, b) = (b, a % b);
    }
    a
}

/// `DateTimeUtils._get_regular_repeat`.
fn regular_repeat(seps: &[(i64, char)]) -> i64 {
    let Some(&(_, c0)) = seps.first() else {
        return 0;
    };
    for &(_, c) in &seps[1..] {
        // The reference compares the one-character strings with `is not`:
        // only Latin-1 characters are interned singletons in CPython.
        if c != c0 || (c0 as u32) >= 256 {
            return 0;
        }
    }
    let positions: Vec<i64> = seps.iter().map(|s| s.0).collect();
    let factor = positions.iter().copied().reduce(gcd).unwrap_or(0);
    // `index * factor in indexes`, with a set instead of a list scan.
    let present: std::collections::HashSet<i64> = positions.iter().copied().collect();
    for index in 1..=positions.len() as i64 {
        if !present.contains(&(index * factor)) {
            return 0;
        }
    }
    factor
}

/// `DateTimeUtils._analyse_integer_picture`.
fn analyse_integer_picture(picture: &str) -> JResult<IntFormat> {
    let mut format = IntFormat::new();
    let chars: Vec<char> = picture.chars().collect();
    let primary: Vec<char> = match chars.iter().rposition(|&c| c == ';') {
        None => chars.clone(),
        Some(semi) => {
            let modifier = &chars[semi + 1..];
            match modifier.first() {
                None => return Err(index_error("string index out of range")),
                Some('o') => format.ordinal = true,
                Some(_) => {}
            }
            chars[..semi].to_vec()
        }
    };
    let primary_str: String = primary.iter().collect();
    match primary_str.as_str() {
        "A" => {
            format.case = Case::Upper;
            format.primary = Primary::Letters;
        }
        "a" => format.primary = Primary::Letters,
        "I" => {
            format.case = Case::Upper;
            format.primary = Primary::Roman;
        }
        "i" => format.primary = Primary::Roman,
        "W" => {
            format.case = Case::Upper;
            format.primary = Primary::Words;
        }
        "Ww" => {
            format.case = Case::Title;
            format.primary = Primary::Words;
        }
        "w" => format.primary = Primary::Words,
        _ => {
            let mut zero_code: Option<u32> = None;
            let mut mandatory = 0i64;
            let mut optional = 0i64;
            let mut seps = Vec::new();
            let mut separator_position = 0i64;
            for &cp in primary.iter().rev() {
                let code = cp as u32;
                let mut digit = false;
                for &group in &DECIMAL_GROUPS {
                    if group <= code && code <= group + 9 {
                        digit = true;
                        mandatory += 1;
                        separator_position += 1;
                        match zero_code {
                            None => zero_code = Some(group),
                            Some(z) if z != group => {
                                return Err(runtime_error(ERR_DIFF_DECIMAL_GROUP));
                            }
                            Some(_) => {}
                        }
                        break;
                    }
                }
                if !digit {
                    if cp == '#' {
                        separator_position += 1;
                        optional += 1;
                    } else {
                        seps.push((separator_position, cp));
                    }
                }
            }
            if mandatory > 0 {
                format.primary = Primary::Decimal;
                format.zero_code = zero_code.unwrap_or(0x30);
                format.mandatory = mandatory;
                format.optional = optional;
                let regular = regular_repeat(&seps);
                if regular > 0 {
                    format.regular = true;
                    format.seps = vec![(regular, seps[0].1)];
                } else {
                    format.regular = false;
                    format.seps = seps;
                }
            } else {
                format.primary = Primary::Sequence;
            }
        }
    }
    Ok(format)
}

const FEW: [&str; 20] = [
    "Zero",
    "One",
    "Two",
    "Three",
    "Four",
    "Five",
    "Six",
    "Seven",
    "Eight",
    "Nine",
    "Ten",
    "Eleven",
    "Twelve",
    "Thirteen",
    "Fourteen",
    "Fifteen",
    "Sixteen",
    "Seventeen",
    "Eighteen",
    "Nineteen",
];
const ORDINALS: [&str; 20] = [
    "Zeroth",
    "First",
    "Second",
    "Third",
    "Fourth",
    "Fifth",
    "Sixth",
    "Seventh",
    "Eighth",
    "Ninth",
    "Tenth",
    "Eleventh",
    "Twelfth",
    "Thirteenth",
    "Fourteenth",
    "Fifteenth",
    "Sixteenth",
    "Seventeenth",
    "Eighteenth",
    "Nineteenth",
];
const DECADES: [&str; 9] = [
    "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety", "Hundred",
];
const MAGNITUDES: [&str; 4] = ["Thousand", "Million", "Billion", "Trillion"];

/// `DateTimeUtils._word_values` (insertion order kept for the parse regex).
static WORD_VALUES: LazyLock<Vec<(String, i64)>> = LazyLock::new(|| {
    let mut out: Vec<(String, i64)> = Vec::new();
    let mut put = |k: String, v: i64| {
        if let Some(e) = out.iter_mut().find(|e| e.0 == k) {
            e.1 = v;
        } else {
            out.push((k, v));
        }
    };
    for (i, w) in FEW.iter().enumerate() {
        put(w.to_lowercase(), i as i64);
    }
    for (i, w) in ORDINALS.iter().enumerate() {
        put(w.to_lowercase(), i as i64);
    }
    for (i, w) in DECADES.iter().enumerate() {
        let lword = w.to_lowercase();
        let v = (i as i64 + 2) * 10;
        put(format!("{}ieth", &lword[..lword.len() - 1]), v);
        put(lword, v);
    }
    put("hundredth".into(), 100);
    put("hundreth".into(), 100);
    for (i, w) in MAGNITUDES.iter().enumerate() {
        let lword = w.to_lowercase();
        let v = 10i64.pow((i as u32 + 1) * 3);
        put(format!("{lword}th"), v);
        put(lword, v);
    }
    out
});

static WORD_MAP: LazyLock<HashMap<&'static str, i64>> =
    LazyLock::new(|| WORD_VALUES.iter().map(|(k, v)| (k.as_str(), *v)).collect());

fn small(b: &BigInt) -> Option<i64> {
    b.to_i64()
}

/// `DateTimeUtils._lookup`.
fn words_lookup(num: &BigInt, prev: bool, ordinal: bool) -> JResult<String> {
    let n = small(num);
    let mut words;
    if let Some(n) = n.filter(|&n| n <= 19) {
        words = if prev {
            " and ".to_string()
        } else {
            String::new()
        };
        let idx = n.max(0) as usize;
        words.push_str(if ordinal { ORDINALS[idx] } else { FEW[idx] });
    } else if let Some(n) = n.filter(|&n| n < 100) {
        let tens = (n as f64 / 10.0).trunc() as usize;
        let remainder = (n as f64 % 10.0) as i64;
        words = if prev {
            " and ".to_string()
        } else {
            String::new()
        };
        words.push_str(DECADES[tens - 2]);
        if remainder > 0 {
            words.push('-');
            words.push_str(&words_lookup(&BigInt::from_i64(remainder), false, ordinal)?);
        } else if ordinal {
            words.pop();
            words.push_str("ieth");
        }
    } else if let Some(n) = n.filter(|&n| n < 1000) {
        let hundreds = (n as f64 / 100.0).trunc() as usize;
        let remainder = (n as f64 % 100.0) as i64;
        words = if prev {
            ", ".to_string()
        } else {
            String::new()
        };
        words.push_str(FEW[hundreds]);
        words.push_str(" Hundred");
        if remainder > 0 {
            words.push_str(&words_lookup(&BigInt::from_i64(remainder), true, ordinal)?);
        } else if ordinal {
            words.push_str("th");
        }
    } else {
        let mag = match num.to_f64() {
            Some(f) => {
                let m = (f.log10() / 3.0).floor() as i64;
                m.min(MAGNITUDES.len() as i64)
            }
            None => MAGNITUDES.len() as i64,
        };
        let factor = BigInt::from_i64(10i64.pow((mag * 3) as u32));
        let numf = num.to_f64().ok_or_else(int_too_large)?;
        let q = (numf / 10f64.powi((mag * 3) as i32)).trunc();
        let mant = BigInt::from_f64_integral(q);
        let remainder = num.sub(&mant.mul(&factor));
        words = if prev {
            ", ".to_string()
        } else {
            String::new()
        };
        words.push_str(&words_lookup(&mant, false, false)?);
        words.push(' ');
        words.push_str(MAGNITUDES[(mag - 1) as usize]);
        if remainder > BigInt::zero() {
            words.push_str(&words_lookup(&remainder, true, ordinal)?);
        } else if ordinal {
            words.push_str("th");
        }
    }
    Ok(words)
}

/// `DateTimeUtils._decimal_to_letters`.
fn decimal_to_letters(value: &BigInt, a: char) -> JResult<String> {
    let mut letters: Vec<char> = Vec::new();
    let mut v = value.clone();
    let one = BigInt::from_i64(1);
    while v > BigInt::zero() {
        let vm1 = v.sub(&one);
        let (_, r) = vm1.divmod_small(26);
        letters.push(char::from_u32(r + a as u32).unwrap_or(a));
        let f = vm1.to_f64().ok_or_else(int_too_large)?;
        v = BigInt::from_f64_integral((f / 26.0).trunc());
    }
    letters.reverse();
    Ok(letters.into_iter().collect())
}

const ROMAN: [(u64, &str); 13] = [
    (1000, "m"),
    (900, "cm"),
    (500, "d"),
    (400, "cd"),
    (100, "c"),
    (90, "xc"),
    (50, "l"),
    (40, "xl"),
    (10, "x"),
    (9, "ix"),
    (5, "v"),
    (4, "iv"),
    (1, "i"),
];

fn recursion_error() -> JErr {
    JErr::py("RecursionError", "maximum recursion depth exceeded")
}

/// `DateTimeUtils._decimal_to_roman` (recursive in the reference: one Python
/// frame per numeral, so very large values exhaust the recursion limit).
fn decimal_to_roman(value: &BigInt) -> JResult<String> {
    let Some(mut v) = value.to_i64().map(|v| v as u64) else {
        return Err(recursion_error());
    };
    if v / 1000 > ROMAN_RECURSION_LIMIT {
        return Err(recursion_error());
    }
    let mut out = String::new();
    let mut frames = 0u64;
    while v > 0 {
        for &(n, letters) in &ROMAN {
            if v >= n {
                out.push_str(letters);
                v -= n;
                frames += 1;
                break;
            }
        }
    }
    if frames > ROMAN_RECURSION_LIMIT {
        return Err(recursion_error());
    }
    Ok(out)
}

/// The reference's regular grouping loop: for `i` in `n..1`, insert the
/// separator at `len(s) - i * position` with `n = int((len(s) - 1) / position)`.
/// Every insertion point lies inside the string, so this is plain grouping
/// from the right, built in one pass.
fn group_regular(chars: &[char], position: i64, sep: char) -> Vec<char> {
    let len = chars.len() as i64;
    let n = ((len as f64 - 1.0) / position as f64) as i64;
    if n <= 0 {
        return chars.to_vec();
    }
    let mut out = Vec::with_capacity(chars.len() + n as usize);
    for (j, &c) in chars.iter().enumerate() {
        let from_end = len - j as i64;
        if j > 0 && from_end % position == 0 && from_end / position <= n {
            out.push(sep);
        }
        out.push(c);
    }
    out
}

/// The reference's irregular grouping loop: separators in reverse order, each
/// inserted at `len(s) - position` of the current string.
fn group_irregular(mut chars: Vec<char>, seps: &[(i64, char)]) -> Vec<char> {
    let len = chars.len() as i64;
    if seps.iter().all(|&(p, _)| (0..=len).contains(&p)) {
        // Positions never exceed the original length, so each separator ends
        // up exactly `position` original characters from the end; ties keep
        // insertion order. Build the result in one pass.
        let mut before: Vec<Vec<char>> = vec![Vec::new(); chars.len() + 1];
        for &(p, sep) in seps.iter().rev() {
            before[(len - p) as usize].push(sep);
        }
        let mut out = Vec::with_capacity(chars.len() + seps.len());
        for (j, c) in chars.into_iter().enumerate() {
            out.extend_from_slice(&before[j]);
            out.push(c);
        }
        out.extend_from_slice(&before[len as usize]);
        return out;
    }
    for &(position, sep) in seps.iter().rev() {
        let pos = chars.len() as i64 - position;
        insert_at(&mut chars, pos, sep);
    }
    chars
}

fn insert_at(s: &mut Vec<char>, pos: i64, c: char) {
    let p = py_bound(pos, s.len());
    s.insert(p, c);
}

/// `DateTimeUtils._format_integer`.
fn format_integer_with(value: &BigInt, format: Option<&IntFormat>) -> JResult<String> {
    let negative = value.is_negative();
    let value = value.abs();
    let Some(format) = format else {
        return Err(JErr::py(
            "AttributeError",
            "'NoneType' object has no attribute 'primary'",
        ));
    };
    let mut formatted = match format.primary {
        Primary::Letters => {
            decimal_to_letters(&value, if format.case == Case::Upper { 'A' } else { 'a' })?
        }
        Primary::Roman => {
            let r = decimal_to_roman(&value)?;
            if format.case == Case::Upper {
                r.to_uppercase()
            } else {
                r
            }
        }
        Primary::Words => {
            let w = words_lookup(&value, false, format.ordinal)?;
            match format.case {
                Case::Upper => upper(&w),
                Case::Lower => casefold(&w),
                Case::Title => w,
            }
        }
        Primary::Decimal => {
            let mut chars: Vec<char> = value.to_string().chars().collect();
            let pad = format.mandatory - chars.len() as i64;
            if pad > 0 {
                let mut padded: Vec<char> = std::iter::repeat_n('0', pad as usize).collect();
                padded.extend(chars);
                chars = padded;
            }
            if format.zero_code != 0x30 {
                for c in &mut chars {
                    *c = char::from_u32(*c as u32 + format.zero_code - 0x30).unwrap_or(*c);
                }
            }
            if format.regular {
                chars = group_regular(&chars, format.seps[0].0, format.seps[0].1);
            } else {
                chars = group_irregular(chars, &format.seps);
            }
            if format.ordinal {
                let last = chars.last().copied();
                let mut suffix = match last {
                    Some('1') => Some("st"),
                    Some('2') => Some("nd"),
                    Some('3') => Some("rd"),
                    _ => None,
                };
                if chars.len() > 1 && chars[chars.len() - 2] == '1' {
                    suffix = None;
                }
                let mut s: String = chars.into_iter().collect();
                s.push_str(suffix.unwrap_or("th"));
                s
            } else {
                chars.into_iter().collect()
            }
        }
        Primary::Sequence => return Err(runtime_error(ERR_SEQUENCE_UNSUPPORTED)),
    };
    if negative {
        formatted.insert(0, '-');
    }
    Ok(formatted)
}

/// `DateTimeUtils.format_integer`.
fn format_integer(value: &BigInt, picture: &str) -> JResult<String> {
    let format = analyse_integer_picture(picture)?;
    format_integer_with(value, Some(&format))
}

/// `picture.rfind(...)` on a picture that is not a string (`None` or `NullValue`).
fn no_rfind(picture: &JV) -> JErr {
    no_attribute(picture, "rfind")
}

fn no_attribute(value: &JV, attribute: &str) -> JErr {
    JErr::py(
        "AttributeError",
        format!(
            "'{}' object has no attribute '{attribute}'",
            value.py_type_name()
        ),
    )
}

/// `len(picture)` on a JSON null picture.
fn null_has_no_len() -> JErr {
    JErr::type_error("object of type 'NullValue' has no len()")
}

pub(crate) fn format_integer_fn(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let value = arg(args, 0);
    if value.is_undef() {
        return Ok(JV::Undef);
    }
    let value = py_int(value)?;
    let picture = arg(args, 1);
    let picture = picture.as_str().ok_or_else(|| no_rfind(picture))?;
    Ok(JV::string(format_integer(&value, picture)?))
}

fn letters_to_decimal(letters: &str, a: char) -> BigInt {
    let mut acc = BigInt::zero();
    for c in letters.chars() {
        let term = i64::from(c as u32) - i64::from(a as u32) + 1;
        acc = acc.mul_small(26).add(&BigInt::from_i64(term));
    }
    acc
}

fn roman_to_decimal(roman: &str) -> JResult<BigInt> {
    let mut decimal = 0i64;
    let mut max = 1i64;
    for c in roman.chars().rev() {
        let value = match c {
            'M' => 1000,
            'D' => 500,
            'C' => 100,
            'L' => 50,
            'X' => 10,
            'V' => 5,
            'I' => 1,
            other => return Err(key_error(&other.to_string())),
        };
        if value < max {
            decimal -= value;
        } else {
            max = value;
            decimal += value;
        }
    }
    Ok(BigInt::from_i64(decimal))
}

/// `re.split(",\\s|\\sand\\s|[\\s\\-]", text)`.
fn split_words(text: &str) -> Vec<String> {
    let chars: Vec<char> = text.chars().collect();
    let mut parts = Vec::new();
    let mut last = 0usize;
    let mut i = 0usize;
    while i < chars.len() {
        let at = |k: usize| chars.get(k).copied();
        let len = if chars[i] == ',' && at(i + 1).is_some_and(is_space) {
            2
        } else if is_space(chars[i])
            && at(i + 1) == Some('a')
            && at(i + 2) == Some('n')
            && at(i + 3) == Some('d')
            && at(i + 4).is_some_and(is_space)
        {
            5
        } else if is_space(chars[i]) || chars[i] == '-' {
            1
        } else {
            0
        };
        if len > 0 {
            parts.push(chars[last..i].iter().collect());
            i += len;
            last = i;
        } else {
            i += 1;
        }
    }
    parts.push(chars[last..].iter().collect());
    parts
}

/// `DateTimeUtils.words_to_number`.
fn words_to_number(text: &str) -> JResult<BigInt> {
    let mut values = Vec::new();
    for part in split_words(text) {
        match WORD_MAP.get(part.as_str()) {
            Some(v) => values.push(*v),
            None => return Err(key_error(&part)),
        }
    }
    let mut segs: Vec<BigInt> = vec![BigInt::zero()];
    let thousand = BigInt::from_i64(1000);
    for value in values {
        let v = BigInt::from_i64(value);
        let top = segs.pop().unwrap_or_else(BigInt::zero);
        if value < 100 {
            let top = if top >= thousand {
                segs.push(top);
                BigInt::zero()
            } else {
                top
            };
            segs.push(top.add(&v));
        } else {
            segs.push(top.mul(&v));
        }
    }
    Ok(segs.iter().fold(BigInt::zero(), |acc, s| acc.add(s)))
}

/// `MatcherPartDecimal.parse`.
fn parse_decimal(value: &str, format: &IntFormat) -> JResult<BigInt> {
    let chars: Vec<char> = value.chars().collect();
    let mut digits: String = if format.ordinal {
        py_slice(&chars, 0, chars.len() as i64 - 2)
    } else {
        value.to_string()
    };
    if format.regular {
        digits = digits.replace(',', "");
    } else if !format.seps.is_empty() {
        // Removing each separator in turn equals removing all of them at once.
        let seps: std::collections::HashSet<char> = format.seps.iter().map(|s| s.1).collect();
        digits.retain(|c| !seps.contains(&c));
    }
    if format.zero_code != 0x30 {
        let mut mapped = String::with_capacity(digits.len());
        for c in digits.chars() {
            let code = i64::from(c as u32) - i64::from(format.zero_code) + 0x30;
            if !(0..0x11_0000).contains(&code) {
                return Err(JErr::value_error("chr() arg not in range(0x110000)"));
            }
            mapped.push(char::from_u32(code as u32).unwrap_or('\u{FFFD}'));
        }
        digits = mapped;
    }
    py_int_str(&digits)
}

#[derive(Debug, Clone)]
enum Matcher {
    Literal,
    TimeZone { gmt: bool, sep: Option<char> },
    Lookup(HashMap<String, i64>),
    Letters(bool),
    Roman(bool),
    Words,
    Decimal(IntFormat),
}

impl Matcher {
    /// The exception `MatcherPart.parse(NULL_VALUE)` raises for integer matchers.
    fn null_parse_error(&self) -> JErr {
        let not_iterable = || JErr::type_error("'NullValue' object is not iterable");
        match self {
            Matcher::Roman(true) => JErr::type_error("'NullValue' object is not reversible"),
            Matcher::Roman(false) => no_attribute(&JV::Null, "upper"),
            Matcher::Words => no_attribute(&JV::Null, "casefold"),
            Matcher::Decimal(format) if format.ordinal => null_has_no_len(),
            Matcher::Decimal(format) if format.regular || !format.seps.is_empty() => {
                no_attribute(&JV::Null, "split")
            }
            Matcher::Decimal(format) if format.zero_code != 0x30 => not_iterable(),
            Matcher::Decimal(_) => JErr::type_error(
                "int() argument must be a string, a bytes-like object or a real number, not 'NullValue'",
            ),
            _ => not_iterable(),
        }
    }

    /// `MatcherPart.parse`; `Ok(None)` for `NotImplementedError` (literals).
    fn parse(&self, value: Option<&str>) -> JResult<Option<BigInt>> {
        if let Matcher::Literal = self {
            return Ok(None);
        }
        let Some(value) = value else {
            return Err(JErr::type_error("'NoneType' object is not subscriptable"));
        };
        Ok(Some(match self {
            Matcher::Literal => unreachable!(),
            Matcher::TimeZone { gmt, sep } => {
                let chars: Vec<char> = value.chars().collect();
                let v: Vec<char> = if *gmt {
                    chars[3.min(chars.len())..].to_vec()
                } else {
                    chars
                };
                let (hours, minutes) = match sep {
                    Some(sep) => {
                        let idx = v.iter().position(|c| c == sep).map_or(-1, |i| i as i64);
                        let h = py_int_str(&py_slice(&v, 0, idx))?;
                        let m = py_int_str(&py_slice(&v, idx + 1, v.len() as i64))?;
                        (h, m)
                    }
                    None => {
                        let numdigits = v.len() as i64 - 1;
                        if numdigits <= 2 {
                            (py_int_str(&v.iter().collect::<String>())?, BigInt::zero())
                        } else {
                            (
                                py_int_str(&py_slice(&v, 0, 3))?,
                                py_int_str(&py_slice(&v, 3, v.len() as i64))?,
                            )
                        }
                    }
                };
                hours.mul_small(60).add(&minutes)
            }
            Matcher::Lookup(map) => match map.get(value) {
                Some(v) => BigInt::from_i64(*v),
                None => return Err(key_error(value)),
            },
            Matcher::Letters(is_upper) => {
                letters_to_decimal(value, if *is_upper { 'A' } else { 'a' })
            }
            Matcher::Roman(is_upper) => {
                if *is_upper {
                    roman_to_decimal(value)?
                } else {
                    roman_to_decimal(&upper(value))?
                }
            }
            Matcher::Words => words_to_number(&casefold(value))?,
            Matcher::Decimal(format) => parse_decimal(value, format)?,
        }))
    }
}

/// `DateTimeUtils._generate_regex_with_component`.
fn regex_with_component(component: Option<char>, format: &IntFormat) -> JResult<(String, Matcher)> {
    let is_upper = format.case == Case::Upper;
    Ok(match format.primary {
        Primary::Letters => (
            (if is_upper { "[A-Z]+" } else { "[a-z]+" }).to_string(),
            Matcher::Letters(is_upper),
        ),
        Primary::Roman => (
            (if is_upper { "[MDCLXVI]+" } else { "[mdclxvi]+" }).to_string(),
            Matcher::Roman(is_upper),
        ),
        Primary::Words => {
            // The reference joins a Python `set` (hash-seed dependent order);
            // longest-first is a deterministic order that matches greedily.
            let mut words: Vec<String> = WORD_VALUES.iter().map(|(k, _)| k.clone()).collect();
            words.push("and".into());
            words.sort_by(|a, b| b.len().cmp(&a.len()).then_with(|| a.cmp(b)));
            words.push("[\\-, ]".into());
            (format!("(?:{})+", words.join("|")), Matcher::Words)
        }
        Primary::Decimal => {
            let mut regex = match component {
                Some('Y') => "[0-9]{2,4}".to_string(),
                Some('M' | 'D' | 'H' | 'h' | 'm' | 's') => "[0-9]{1,2}".to_string(),
                _ => "[0-9]+".to_string(),
            };
            if format.ordinal {
                regex.push_str("(?:th|st|nd|rd)");
            }
            (regex, Matcher::Decimal(format.clone()))
        }
        Primary::Sequence => return Err(runtime_error(ERR_SEQUENCE_UNSUPPORTED)),
    })
}

/// `DateTimeUtils.parse_integer`.
fn parse_integer(value: &str, picture: &str) -> JResult<BigInt> {
    let format = analyse_integer_picture(picture)?;
    let (_, matcher) = regex_with_component(None, &format)?;
    Ok(matcher.parse(Some(value))?.unwrap_or_else(BigInt::zero))
}

pub(crate) fn parse_integer_fn(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let value = arg(args, 0);
    if value.is_undef() {
        return Ok(JV::Undef);
    }
    let picture = arg(args, 1);
    let picture = picture.as_str().ok_or_else(|| no_rfind(picture))?;
    match value.as_str() {
        Some(value) => Ok(number::from_big(parse_integer(value, picture)?)),
        None => {
            // A JSON null reaches `MatcherPart.parse` after the picture is analysed.
            let format = analyse_integer_picture(picture)?;
            let (_, matcher) = regex_with_component(None, &format)?;
            Err(matcher.null_parse_error())
        }
    }
}

// ---------------------------------------------------------------------------
// Calendar arithmetic (proleptic Gregorian, days since 1970-01-01)
// ---------------------------------------------------------------------------

fn days_from_civil(y: i64, m: i64, d: i64) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let mp = (m + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe - 719_468
}

fn civil_from_days(z: i64) -> (i64, i64, i64) {
    let z = z + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    (if m <= 2 { y + 1 } else { y }, m, d)
}

fn is_leap(y: i64) -> bool {
    y % 4 == 0 && (y % 100 != 0 || y % 400 == 0)
}

fn days_in_month(y: i64, m: i64) -> i64 {
    match m {
        2 => {
            if is_leap(y) {
                29
            } else {
                28
            }
        }
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}

/// ISO weekday (Monday = 1).
fn iso_weekday(days: i64) -> i64 {
    (days + 3).rem_euclid(7) + 1
}

const MIN_DAYS: i64 = -719_162; // 0001-01-01
const MAX_DAYS: i64 = 2_932_896; // 9999-12-31

fn check_date(y: i64, m: i64, d: i64) -> JResult<i64> {
    if !(1..=9999).contains(&y) {
        return Err(JErr::value_error(format!("year {y} is out of range")));
    }
    if !(1..=12).contains(&m) {
        return Err(JErr::value_error("month must be in 1..12"));
    }
    if d < 1 || d > days_in_month(y, m) {
        return Err(JErr::value_error("day is out of range for month"));
    }
    Ok(days_from_civil(y, m, d))
}

fn date_add(days: i64, delta: i64) -> JResult<i64> {
    let r = days + delta;
    if (MIN_DAYS..=MAX_DAYS).contains(&r) {
        Ok(r)
    } else {
        Err(overflow("date value out of range"))
    }
}

#[derive(Debug, Clone, Copy)]
struct DateTime {
    year: i64,
    month: i64,
    day: i64,
    hour: i64,
    minute: i64,
    second: i64,
    microsecond: i64,
}

impl DateTime {
    fn days(&self) -> i64 {
        days_from_civil(self.year, self.month, self.day)
    }

    fn from_epoch(secs: i64, microsecond: i64) -> Self {
        let days = secs.div_euclid(86_400);
        let sod = secs.rem_euclid(86_400);
        let (year, month, day) = civil_from_days(days);
        Self {
            year,
            month,
            day,
            hour: sod / 3600,
            minute: sod % 3600 / 60,
            second: sod % 60,
            microsecond,
        }
    }

    /// Microseconds since the epoch (as an aware UTC datetime).
    fn epoch_micros(&self) -> i128 {
        let secs = i128::from(self.days()) * 86_400
            + i128::from(self.hour) * 3600
            + i128::from(self.minute) * 60
            + i128::from(self.second);
        secs * 1_000_000 + i128::from(self.microsecond)
    }
}

/// `datetime.timestamp()` of an aware datetime: correctly rounded `us / 10**6`.
fn timestamp_seconds(micros: i128) -> f64 {
    format!("{micros}e-6").parse().unwrap_or(f64::NAN)
}

fn round_half_even(x: f64) -> f64 {
    let r = x.round();
    if (x - r).abs() == 0.5 {
        2.0 * (x / 2.0).round()
    } else {
        r
    }
}

/// `datetime.datetime.fromtimestamp(t, timezone.utc)`.
fn from_timestamp_utc(t: f64) -> JResult<DateTime> {
    if t.is_nan() {
        return Err(JErr::value_error("Invalid value NaN (not a number)"));
    }
    let mut intpart = t.trunc();
    let mut floatpart = round_half_even((t - intpart) * 1e6);
    if floatpart >= 1e6 {
        floatpart -= 1e6;
        intpart += 1.0;
    } else if floatpart < 0.0 {
        floatpart += 1e6;
        intpart -= 1.0;
    }
    if !(-9_223_372_036_854_775_808.0..9_223_372_036_854_775_808.0).contains(&intpart) {
        return Err(overflow("timestamp out of range for platform time_t"));
    }
    let secs = intpart as i64;
    let days = secs.div_euclid(86_400);
    let (year, _, _) = civil_from_days(days);
    if i32::try_from(year - 1900).is_err() {
        return Err(JErr::py(
            "OSError",
            "[Errno 75] Value too large for defined data type",
        ));
    }
    if !(1..=9999).contains(&year) {
        return Err(JErr::value_error(format!("year {year} is out of range")));
    }
    Ok(DateTime::from_epoch(secs, floatpart as i64))
}

/// `datetime.datetime.utcnow()`.
fn utc_now() -> DateTime {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default();
    DateTime::from_epoch(now.as_secs() as i64, i64::from(now.subsec_micros()))
}

fn iso_week1_monday(year: i64) -> i64 {
    let first = days_from_civil(year, 1, 1);
    let first_weekday = (first + 3).rem_euclid(7);
    let mut monday = first - first_weekday;
    if first_weekday > 3 {
        monday += 7;
    }
    monday
}

/// `date.isocalendar().week`.
fn iso_week(dt: &DateTime) -> i64 {
    let mut year = dt.year;
    let today = dt.days();
    let mut week1 = iso_week1_monday(year);
    let mut week = (today - week1).div_euclid(7);
    if week < 0 {
        year -= 1;
        week1 = iso_week1_monday(year);
        week = (today - week1).div_euclid(7);
    } else if week >= 52 && today >= iso_week1_monday(year + 1) {
        week = 0;
    }
    week + 1
}

/// `DateTimeUtils.start_of_first_week`.
fn start_of_first_week(year: i64, month: i64) -> JResult<i64> {
    let first = check_date(year, month, 1)?;
    let dow = iso_weekday(first);
    if dow > 4 {
        date_add(first, 8 - dow)
    } else {
        date_add(first, -(dow - 1))
    }
}

fn next_month(y: i64, m: i64) -> (i64, i64) {
    if m == 12 { (y + 1, 1) } else { (y, m + 1) }
}

fn previous_month(y: i64, m: i64) -> (i64, i64) {
    if m == 1 { (y - 1, 12) } else { (y, m - 1) }
}

fn delta_weeks(start: i64, end: i64) -> i64 {
    (((end - start) as f64 * 86_400.0) / 604_800.0 + 1.0) as i64
}

fn week_in_month(dt: &DateTime) -> JResult<i64> {
    let start1 = start_of_first_week(dt.year, dt.month)?;
    let today = dt.days();
    let mut week = delta_weeks(start1, today);
    if week > 4 {
        let (ny, nm) = next_month(dt.year, dt.month);
        if today >= start_of_first_week(ny, nm)? {
            week = 1;
        }
    } else if week < 1 {
        let (py, pm) = previous_month(dt.year, dt.month);
        week = delta_weeks(start_of_first_week(py, pm)?, today);
    }
    Ok(week)
}

fn iso_week_numbering_year(dt: &DateTime) -> JResult<i64> {
    let start = start_of_first_week(dt.year, 1)?;
    let end = start_of_first_week(dt.year + 1, 1)?;
    let now = dt.days();
    Ok(if now < start {
        dt.year - 1
    } else if now >= end {
        dt.year + 1
    } else {
        dt.year
    })
}

fn iso_week_numbering_month(dt: &DateTime) -> JResult<i64> {
    let start = start_of_first_week(dt.year, dt.month)?;
    let (ny, nm) = next_month(dt.year, dt.month);
    let end = start_of_first_week(ny, nm)?;
    let now = dt.days();
    Ok(if now < start {
        previous_month(dt.year, dt.month).1
    } else if now >= end {
        nm
    } else {
        dt.month
    })
}

/// Value of `DateTimeUtils._get_datetime_fragment` (a string in the reference).
#[derive(Debug, Clone)]
enum Frag {
    Int(i64),
    Str(&'static str),
}

impl Frag {
    fn text(&self) -> String {
        match self {
            Frag::Int(i) => i.to_string(),
            Frag::Str(s) => (*s).to_string(),
        }
    }

    /// `int(float(fragment))`.
    fn int(&self) -> JResult<i64> {
        match self {
            Frag::Int(i) => Ok(*i),
            Frag::Str(s) => match parse_py_float(s) {
                Some(f) if f.is_finite() => Ok(f.trunc() as i64),
                _ => Err(JErr::value_error(format!(
                    "could not convert string to float: {}",
                    drc_core::pystr::repr(s)
                ))),
            },
        }
    }
}

fn fragment(dt: &DateTime, component: char) -> JResult<Frag> {
    Ok(match component {
        'Y' => Frag::Int(dt.year),
        'M' => Frag::Int(dt.month),
        'D' => Frag::Int(dt.day),
        'd' => Frag::Int(dt.days() - days_from_civil(dt.year, 1, 1) + 1),
        'F' => Frag::Int(iso_weekday(dt.days())),
        'W' => Frag::Int(iso_week(dt)),
        'w' => Frag::Int(week_in_month(dt)?),
        'X' => Frag::Int(iso_week_numbering_year(dt)?),
        'x' => Frag::Int(iso_week_numbering_month(dt)?),
        'H' => Frag::Int(dt.hour),
        'h' => Frag::Int(match dt.hour {
            0 => 12,
            h if h > 12 => h - 12,
            h => h,
        }),
        'P' => Frag::Str(if dt.hour < 12 { "am" } else { "pm" }),
        'm' => Frag::Int(dt.minute),
        's' => Frag::Int(dt.second),
        'f' => Frag::Int((dt.microsecond as f64 / 1000.0).trunc() as i64),
        'C' | 'E' => Frag::Str("ISO"),
        _ => Frag::Str(""),
    })
}

// ---------------------------------------------------------------------------
// Date/time pictures
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
struct SpecPart {
    literal: Option<String>,
    component: char,
    width: Option<(Option<i64>, Option<i64>)>,
    presentation2: Option<char>,
    ordinal: bool,
    names: Option<Case>,
    integer_format: Option<IntFormat>,
    n: i64,
}

impl SpecPart {
    fn literal(value: String) -> Self {
        Self {
            literal: Some(value),
            component: '\0',
            width: None,
            presentation2: None,
            ordinal: false,
            names: None,
            integer_format: None,
            n: 0,
        }
    }
}

fn default_presentation(component: char) -> Option<&'static str> {
    Some(match component {
        'Y' | 'M' | 'D' | 'd' | 'W' | 'w' | 'X' | 'x' | 'H' | 'h' | 'f' => "1",
        'F' | 'P' | 'C' | 'E' => "n",
        'm' | 's' => "01",
        'Z' | 'z' => "01:01",
        _ => return None,
    })
}

fn parse_width(wm: Option<&str>) -> JResult<Option<i64>> {
    match wm {
        None | Some("*") => Ok(None),
        Some(s) => {
            let b = py_int_str(s)?;
            Ok(Some(b.to_i64().unwrap_or(if b.is_negative() {
                i64::MIN
            } else {
                i64::MAX
            })))
        }
    }
}

fn add_literal(parts: &mut Vec<SpecPart>, chars: &[char], start: usize, end: usize) {
    if end > start {
        let literal: String = chars[start..end].iter().collect();
        parts.push(SpecPart::literal(literal.replace("]]", "]")));
    }
}

/// `DateTimeUtils._analyse_datetime_picture`.
fn analyse_datetime_picture(picture: &str) -> JResult<Vec<SpecPart>> {
    let chars: Vec<char> = picture.chars().collect();
    let mut parts = Vec::new();
    let mut start = 0usize;
    let mut pos = 0usize;
    while pos < chars.len() {
        if chars[pos] == '[' {
            if chars.get(pos + 1) == Some(&'[') {
                add_literal(&mut parts, &chars, start, pos);
                parts.push(SpecPart::literal("[".into()));
                pos += 2;
                start = pos;
                continue;
            }
            add_literal(&mut parts, &chars, start, pos);
            start = pos;
            pos = match chars[start..].iter().position(|&c| c == ']') {
                Some(i) => start + i,
                None => return Err(runtime_error(ERR_NO_CLOSING_BRACKET)),
            };
            let marker: Vec<char> = chars[start + 1..pos]
                .iter()
                .copied()
                .filter(|&c| !is_space(c))
                .collect();
            let Some(&component) = marker.first() else {
                return Err(index_error("string index out of range"));
            };
            let mut part = SpecPart::literal(String::new());
            part.literal = None;
            part.component = component;
            let pres_mod: Vec<char> = match marker.iter().rposition(|&c| c == ',') {
                Some(comma) => {
                    let width_mod: Vec<char> = marker[comma + 1..].to_vec();
                    let (min, max): (String, Option<String>) =
                        match width_mod.iter().position(|&c| c == '-') {
                            None => (width_mod.iter().collect(), None),
                            Some(dash) => (
                                width_mod[..dash].iter().collect(),
                                Some(width_mod[dash + 1..].iter().collect()),
                            ),
                        };
                    part.width = Some((parse_width(Some(&min))?, parse_width(max.as_deref())?));
                    if comma >= 1 {
                        marker[1..comma].to_vec()
                    } else {
                        Vec::new()
                    }
                }
                None => marker[1..].to_vec(),
            };
            let presentation1: String = if pres_mod.len() == 1 {
                pres_mod.iter().collect()
            } else if pres_mod.len() > 1 {
                let last = pres_mod[pres_mod.len() - 1];
                if "atco".contains(last) {
                    part.presentation2 = Some(last);
                    if last == 'o' {
                        part.ordinal = true;
                    }
                    pres_mod[..pres_mod.len() - 1].iter().collect()
                } else {
                    pres_mod.iter().collect()
                }
            } else {
                match default_presentation(component) {
                    Some(p) => p.to_string(),
                    None => return Err(key_error(&component.to_string())),
                }
            };
            let mut p1 = presentation1.chars();
            match (p1.next(), p1.next()) {
                (Some('n'), _) => part.names = Some(Case::Lower),
                (Some('N'), second) => {
                    part.names = Some(if second == Some('n') {
                        Case::Title
                    } else {
                        Case::Upper
                    });
                }
                _ if "YMDdFWwXxHhmsf".contains(component) => {
                    let mut pattern = presentation1.clone();
                    if let Some(p2) = part.presentation2 {
                        pattern.push(';');
                        pattern.push(p2);
                    }
                    let mut format = analyse_integer_picture(&pattern)?;
                    format.ordinal = part.ordinal;
                    if let Some((Some(w0), _)) = part.width
                        && format.mandatory < w0
                    {
                        format.mandatory = w0;
                    }
                    if component == 'Y' {
                        part.n = -1;
                        if let Some((_, Some(w1))) = part.width {
                            part.n = w1;
                            format.mandatory = w1;
                        } else {
                            let w = format.mandatory + format.optional;
                            if w >= 2 {
                                part.n = w;
                            }
                        }
                    }
                    part.integer_format = Some(format);
                }
                _ => {}
            }
            if component == 'Z' || component == 'z' {
                let mut format = analyse_integer_picture(&presentation1)?;
                format.ordinal = part.ordinal;
                part.integer_format = Some(format);
            }
            parts.push(part);
            start = pos + 1;
        }
        pos += 1;
    }
    add_literal(&mut parts, &chars, start, pos);
    Ok(parts)
}

const DAYS: [&str; 8] = [
    "",
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
];
const MONTHS: [&str; 12] = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
];

fn py_list_get<'a>(list: &[&'a str], idx: i64) -> JResult<&'a str> {
    let len = list.len() as i64;
    let i = if idx < 0 { idx + len } else { idx };
    if (0..len).contains(&i) {
        Ok(list[i as usize])
    } else {
        Err(index_error("list index out of range"))
    }
}

/// `str(int(int(math.fmod(year, 10 ** n))))`.
fn year_mod(year: i64, n: i64) -> JResult<i64> {
    let modulus = if n >= 0 {
        let mut p = BigInt::from_i64(1);
        for _ in 0..n.min(400) {
            p = p.mul_small(10);
        }
        if n > 400 {
            return Err(int_too_large());
        }
        p.to_f64().ok_or_else(int_too_large)?
    } else {
        10f64.powf(n as f64)
    };
    if modulus == 0.0 {
        return Err(JErr::value_error("math domain error"));
    }
    Ok(((year as f64) % modulus).trunc() as i64)
}

fn format_component(
    dt: &DateTime,
    part: &SpecPart,
    offset_hours: i64,
    offset_minutes: i64,
) -> JResult<String> {
    let c = part.component;
    let frag = fragment(dt, c)?;
    if "YMDdFWwXxHhms".contains(c) {
        let mut value = frag;
        if c == 'Y' && part.n != -1 {
            value = Frag::Int(year_mod(value.int()?, part.n)?);
        }
        if let Some(names) = part.names {
            let mut name = match c {
                'M' | 'x' => py_list_get(&MONTHS, value.int()? - 1)?.to_string(),
                'F' => py_list_get(&DAYS, value.int()?)?.to_string(),
                _ => return Err(runtime_error(ERR_INVALID_NAME_MODIFIER)),
            };
            name = match names {
                Case::Upper => upper(&name),
                Case::Lower => casefold(&name),
                Case::Title => name,
            };
            if let Some((_, max)) = part.width {
                let Some(max) = max else {
                    return Err(JErr::type_error(
                        "'>' not supported between instances of 'int' and 'NoneType'",
                    ));
                };
                let chars: Vec<char> = name.chars().collect();
                if chars.len() as i64 > max {
                    name = py_slice(&chars, 0, max);
                }
            }
            Ok(name)
        } else {
            format_integer_with(
                &BigInt::from_i64(value.int()?),
                part.integer_format.as_ref(),
            )
        }
    } else if c == 'f' {
        format_integer_with(&BigInt::from_i64(frag.int()?), part.integer_format.as_ref())
    } else if c == 'Z' || c == 'z' {
        let format = part
            .integer_format
            .as_ref()
            .expect("timezone parts carry an integer format");
        let offset = offset_hours * 100 + offset_minutes;
        let mut value = if format.regular {
            format_integer_with(&BigInt::from_i64(offset), Some(format))?
        } else {
            match format.mandatory {
                1 | 2 => {
                    let mut v = format_integer_with(&BigInt::from_i64(offset_hours), Some(format))?;
                    if offset_minutes != 0 {
                        v.push(':');
                        v.push_str(&format_integer(&BigInt::from_i64(offset_minutes), "00")?);
                    }
                    v
                }
                3 | 4 => format_integer_with(&BigInt::from_i64(offset), Some(format))?,
                _ => return Err(runtime_error(ERR_TIMEZONE_FORMAT)),
            }
        };
        if offset >= 0 {
            value.insert(0, '+');
        }
        if c == 'z' {
            value.insert_str(0, "GMT");
        }
        if offset == 0 && part.presentation2 == Some('t') {
            value = "Z".into();
        }
        Ok(value)
    } else if c == 'P' {
        let text = frag.text();
        Ok(if part.names == Some(Case::Upper) {
            upper(&text)
        } else {
            text
        })
    } else {
        Ok(frag.text())
    }
}

static ISO8601_SPEC: LazyLock<Vec<SpecPart>> = LazyLock::new(|| {
    analyse_datetime_picture("[Y0001]-[M01]-[D01]T[H01]:[m01]:[s01].[f001][Z01:01t]")
        .expect("the ISO 8601 picture is valid")
});

/// Python `int / 100.0` style conversion of an int to float.
fn big_f64(b: &BigInt) -> JResult<f64> {
    b.to_f64().ok_or_else(int_too_large)
}

/// `DateTimeUtils.format_datetime`.
fn format_datetime(
    millis: &BigInt,
    picture: Option<&str>,
    timezone: Option<&str>,
) -> JResult<String> {
    let (mut offset_hours, mut offset_minutes) = (0i64, 0i64);
    if let Some(tz) = timezone {
        let offset = py_int_str(tz)?;
        let f = big_f64(&offset)?;
        offset_hours = (f / 100.0).trunc() as i64;
        offset_minutes = (f % 100.0) as i64;
    }
    let owned;
    let spec: &[SpecPart] = match picture {
        None => &ISO8601_SPEC,
        Some(p) => {
            owned = analyse_datetime_picture(p)?;
            &owned
        }
    };
    let offset_millis =
        BigInt::from_i128((60 * i128::from(offset_hours) + i128::from(offset_minutes)) * 60 * 1000);
    let t = big_f64(&millis.add(&offset_millis))? / 1000.0;
    let dt = from_timestamp_utc(t)?;
    let mut out = String::new();
    for part in spec {
        match &part.literal {
            Some(lit) => out.push_str(lit),
            None => out.push_str(&format_component(&dt, part, offset_hours, offset_minutes)?),
        }
    }
    Ok(out)
}

/// `datetime(year, month, day, hour, minute, second, microsecond)` argument
/// conversion and validation.
fn c_int(v: i128) -> JResult<i64> {
    if v > i128::from(i64::MAX) || v < i128::from(i64::MIN) {
        return Err(overflow("Python int too large to convert to C long"));
    }
    if v > i128::from(i32::MAX) {
        return Err(overflow("signed integer is greater than maximum"));
    }
    if v < i128::from(i32::MIN) {
        return Err(overflow("signed integer is less than minimum"));
    }
    Ok(v as i64)
}

fn make_datetime(fields: [i128; 7]) -> JResult<DateTime> {
    let mut v = [0i64; 7];
    for (slot, f) in v.iter_mut().zip(fields) {
        *slot = c_int(f)?;
    }
    let [year, month, day, hour, minute, second, microsecond] = v;
    check_date(year, month, day)?;
    if !(0..=23).contains(&hour) {
        return Err(JErr::value_error("hour must be in 0..23"));
    }
    if !(0..=59).contains(&minute) {
        return Err(JErr::value_error("minute must be in 0..59"));
    }
    if !(0..=59).contains(&second) {
        return Err(JErr::value_error("second must be in 0..59"));
    }
    if !(0..=999_999).contains(&microsecond) {
        return Err(JErr::value_error("microsecond must be in 0..999999"));
    }
    Ok(DateTime {
        year,
        month,
        day,
        hour,
        minute,
        second,
        microsecond,
    })
}

fn comp(components: &HashMap<char, i128>, c: char) -> i128 {
    components.get(&c).copied().unwrap_or(0)
}

fn is_type(type_: u32, mask: u32) -> bool {
    (!type_ & mask) == 0 && (type_ & mask) != 0
}

struct MatchPart {
    regex: String,
    component: Option<char>,
    matcher: Matcher,
}

/// `DateTimeUtils.parse_datetime`.
#[allow(clippy::map_entry)]
fn parse_datetime(timestamp: Option<&str>, picture: &str) -> JResult<JV> {
    let spec = analyse_datetime_picture(picture)?;
    let mut parts: Vec<MatchPart> = Vec::new();
    for part in &spec {
        let (regex, matcher) = if let Some(lit) = &part.literal {
            // The reference "escapes" with `\g<0>`, i.e. inserts literals verbatim.
            (lit.clone(), Matcher::Literal)
        } else if part.component == 'Z' || part.component == 'z' {
            let format = part
                .integer_format
                .as_ref()
                .expect("timezone parts carry an integer format");
            let separator = format.seps.len() == 1 && format.regular;
            let mut regex = String::new();
            if part.component == 'z' {
                regex.push_str("GMT");
            }
            regex.push_str("[-+][0-9]+");
            let sep = if separator {
                Some(format.seps[0].1)
            } else {
                None
            };
            if let Some(sep) = sep {
                regex.push(sep);
                regex.push_str("[0-9]+");
            }
            (
                regex,
                Matcher::TimeZone {
                    gmt: part.component == 'z',
                    sep,
                },
            )
        } else if let Some(format) = &part.integer_format {
            regex_with_component(Some(part.component), format)?
        } else {
            let mut lookup = HashMap::new();
            let max = part.width.and_then(|w| w.1);
            let key = |name: &str| -> String {
                match max {
                    Some(m) => py_slice(&name.chars().collect::<Vec<_>>(), 0, m),
                    None => name.to_string(),
                }
            };
            match part.component {
                'M' | 'x' => {
                    for (i, m) in MONTHS.iter().enumerate() {
                        lookup.insert(key(m), i as i64 + 1);
                    }
                }
                'F' => {
                    for (i, d) in DAYS.iter().enumerate().skip(1) {
                        lookup.insert(key(d), i as i64);
                    }
                }
                'P' => {
                    lookup.insert("am".into(), 0);
                    lookup.insert("AM".into(), 0);
                    lookup.insert("pm".into(), 1);
                    lookup.insert("PM".into(), 1);
                }
                _ => return Err(runtime_error(ERR_INVALID_NAME_MODIFIER)),
            }
            ("[a-zA-Z]+".to_string(), Matcher::Lookup(lookup))
        };
        parts.push(MatchPart {
            regex,
            component: if part.literal.is_some() {
                None
            } else {
                Some(part.component)
            },
            matcher,
        });
    }
    let mut full = String::from("^");
    for p in &parts {
        full.push('(');
        full.push_str(&p.regex);
        full.push(')');
    }
    full.push('$');
    let re = JRegex::compile(&full, true, false)?;
    // `None` is a JSON null (`NullValue`) reaching `pattern.search`.
    let Some(timestamp) = timestamp else {
        return Err(JErr::type_error(
            "expected string or bytes-like object, got 'NullValue'",
        ));
    };
    let Some(spans) = re.search_at(timestamp, 0)? else {
        return Ok(JV::Undef);
    };
    let mut components: HashMap<char, i128> = HashMap::new();
    for i in 1..=re.group_count() {
        let Some(mpart) = parts.get(i - 1) else {
            return Err(index_error("list index out of range"));
        };
        let text = spans
            .get(i)
            .copied()
            .flatten()
            .map(|(s, e)| &timestamp[s..e]);
        if let Some(value) = mpart.matcher.parse(text)?
            && let Some(c) = mpart.component
        {
            components.insert(c, big_to_i128(&value));
        }
    }
    if components.is_empty() {
        return Ok(JV::Undef);
    }
    let mask_of = |letters: &str, components: &HashMap<char, i128>| -> u32 {
        letters.chars().fold(0u32, |m, c| {
            (m << 1) | u32::from(components.contains_key(&c))
        })
    };
    let mask = mask_of("YXMxWwdD", &components);
    let date_a = is_type(161, mask);
    let date_b = !date_a && is_type(130, mask);
    let date_c = is_type(84, mask);
    let date_d = !date_c && is_type(72, mask);
    let mask = mask_of("PHhmsf", &components);
    let time_a = is_type(23, mask);
    let time_b = !time_a && is_type(47, mask);
    let date_comps = if date_b {
        "YB"
    } else if date_c {
        "XxwF"
    } else if date_d {
        "XWF"
    } else {
        "YMD"
    };
    let time_comps = if time_b { "Phmsf" } else { "Hmsf" };
    let now = utc_now();
    let mut start_specified = false;
    let mut end_specified = false;
    for part in date_comps.chars().chain(time_comps.chars()) {
        if components.contains_key(&part) {
            start_specified = true;
            if end_specified {
                return Err(runtime_error(ERR_MISSING_FORMAT));
            }
        } else if start_specified {
            components.insert(part, if "MDd".contains(part) { 1 } else { 0 });
            end_specified = true;
        } else {
            components.insert(part, i128::from(fragment(&now, part)?.int()?));
        }
    }
    let m = comp(&components, 'M');
    components.insert(
        'M',
        if components.contains_key(&'M') && m > 0 {
            m - 1
        } else {
            0
        },
    );
    if date_b {
        let y = c_int(comp(&components, 'Y'))?;
        let jan1 = check_date(y, 1, 1)?;
        let delta = comp(&components, 'd') - 1;
        if delta.abs() > 999_999_999 {
            return Err(overflow(&format!(
                "days={delta}; must have magnitude <= 999999999"
            )));
        }
        let day = date_add(jan1, delta as i64)?;
        let (_, month, dom) = civil_from_days(day);
        components.insert('M', i128::from(month - 1));
        components.insert('D', i128::from(dom));
    }
    if date_c || date_d {
        return Err(runtime_error(ERR_MISSING_FORMAT));
    }
    if time_b {
        let h = comp(&components, 'h');
        let mut hour = if h == 12 { 0 } else { h };
        if comp(&components, 'P') == 1 {
            hour += 12;
        }
        components.insert('H', hour);
    }
    let cal = make_datetime([
        comp(&components, 'Y'),
        comp(&components, 'M') + 1,
        comp(&components, 'D'),
        comp(&components, 'H'),
        comp(&components, 'm'),
        comp(&components, 's'),
        comp(&components, 'f').saturating_mul(1000),
    ])?;
    let mut millis = timestamp_seconds(cal.epoch_micros()) * 1000.0;
    if let Some(z) = components.get(&'Z').or_else(|| components.get(&'z')) {
        millis -= (z.saturating_mul(60_000)) as f64;
    }
    number::py_int_of_float(millis)
}

// ---------------------------------------------------------------------------
// datetime.fromisoformat (CPython 3.12 C implementation) and strptime("%Y")
// ---------------------------------------------------------------------------

struct Bytes<'a>(&'a [u8]);

impl Bytes<'_> {
    fn at(&self, i: usize) -> u8 {
        self.0.get(i).copied().unwrap_or(0)
    }

    /// `parse_digits`.
    fn digits(&self, p: &mut usize, n: usize) -> Option<i64> {
        let mut v = 0i64;
        for _ in 0..n {
            let c = self.at(*p);
            if !c.is_ascii_digit() {
                return None;
            }
            v = v * 10 + i64::from(c - b'0');
            *p += 1;
        }
        Some(v)
    }
}

fn find_separator(b: &Bytes<'_>, len: usize) -> Option<usize> {
    if len == 7 {
        return Some(7);
    }
    if b.at(4) == b'-' {
        if b.at(5) == b'W' {
            if len < 8 {
                return None;
            }
            if len > 8 && b.at(8) == b'-' {
                if len == 9 {
                    return None;
                }
                if len > 10 && b.at(10).is_ascii_digit() {
                    return Some(8);
                }
                return Some(10);
            }
            Some(8)
        } else {
            Some(10)
        }
    } else if b.at(4) == b'W' {
        let mut idx = 7;
        while idx < len && b.at(idx).is_ascii_digit() {
            idx += 1;
        }
        if idx < 9 {
            return Some(idx);
        }
        Some(if idx % 2 == 0 { 7 } else { 8 })
    } else {
        Some(8)
    }
}

/// `iso_to_ymd`.
fn iso_to_ymd(year: i64, week: i64, day: i64) -> Option<(i64, i64, i64)> {
    if !(1..53).contains(&week) {
        let mut out_of_range = true;
        if week == 53 {
            let first_weekday = (days_from_civil(year, 1, 1) + 3).rem_euclid(7);
            if first_weekday == 3 || (first_weekday == 2 && is_leap(year)) {
                out_of_range = false;
            }
        }
        if out_of_range {
            return None;
        }
    }
    if !(1..8).contains(&day) {
        return None;
    }
    let ordinal = iso_week1_monday(year) + (week - 1) * 7 + day - 1;
    Some(civil_from_days(ordinal))
}

fn parse_iso_date(b: &Bytes<'_>, len: usize) -> Option<(i64, i64, i64)> {
    let mut p = 0usize;
    let year = b.digits(&mut p, 4)?;
    let uses_sep = b.at(p) == b'-';
    if uses_sep {
        p += 1;
    }
    if b.at(p) == b'W' {
        p += 1;
        let week = b.digits(&mut p, 2)?;
        let day = if p < len {
            if uses_sep {
                let c = b.at(p);
                p += 1;
                if c != b'-' {
                    return None;
                }
            }
            b.digits(&mut p, 1)?
        } else {
            1
        };
        return iso_to_ymd(year, week, day);
    }
    let month = b.digits(&mut p, 2)?;
    if uses_sep {
        let c = b.at(p);
        p += 1;
        if c != b'-' {
            return None;
        }
    }
    let day = b.digits(&mut p, 2)?;
    Some((year, month, day))
}

/// `parse_hh_mm_ss_ff`: `(rv, [h, m, s, us])`, `rv < 0` on error.
fn parse_hh_mm_ss_ff(b: &Bytes<'_>, start: usize, end: usize) -> (i32, [i64; 4]) {
    let mut vals = [0i64; 4];
    let mut p = start;
    let mut has_sep = true;
    let mut i = 0;
    while i < 3 {
        let Some(v) = b.digits(&mut p, 2) else {
            return (-3, vals);
        };
        vals[i] = v;
        let c = b.at(p);
        p += 1;
        if i == 0 {
            has_sep = c == b':';
        }
        if p >= end {
            return (i32::from(c != 0), vals);
        } else if has_sep && c == b':' {
            i += 1;
            continue;
        } else if c == b'.' || c == b',' {
            break;
        } else if !has_sep {
            p -= 1;
        } else {
            return (-4, vals);
        }
        i += 1;
    }
    let to_parse = (end - p).min(6);
    let Some(mut us) = b.digits(&mut p, to_parse) else {
        return (-3, vals);
    };
    const CORRECTION: [i64; 5] = [100_000, 10_000, 1000, 100, 10];
    if (1..6).contains(&to_parse) {
        us *= CORRECTION[to_parse - 1];
    }
    vals[3] = us;
    while b.at(p).is_ascii_digit() {
        p += 1;
    }
    (i32::from(b.at(p) != 0), vals)
}

/// `parse_isoformat_time`: `(rv, time fields, tz offset in microseconds)`.
fn parse_iso_time(b: &Bytes<'_>, start: usize, len: usize) -> (i32, [i64; 4], i64) {
    let end = start + len;
    let mut tz = start;
    loop {
        let c = b.at(tz);
        if c == b'Z' || c == b'+' || c == b'-' {
            break;
        }
        tz += 1;
        if tz >= end {
            break;
        }
    }
    let (rv, vals) = parse_hh_mm_ss_ff(b, start, tz);
    if rv < 0 {
        return (rv, vals, 0);
    }
    if tz == end {
        return (if rv == 1 { -5 } else { 0 }, vals, 0);
    }
    if b.at(tz) == b'Z' {
        return (if b.at(tz + 1) != 0 { -5 } else { 1 }, vals, 0);
    }
    let sign = if b.at(tz) == b'-' { -1 } else { 1 };
    let (rv, tzv) = parse_hh_mm_ss_ff(b, tz + 1, end);
    let offset = sign * ((tzv[0] * 3600 + tzv[1] * 60 + tzv[2]) * 1_000_000 + tzv[3]);
    (if rv != 0 { -5 } else { 1 }, vals, offset)
}

/// `repr(datetime.timedelta(microseconds=us))`.
fn timedelta_repr(us: i64) -> String {
    let days = us.div_euclid(86_400_000_000);
    let rest = us.rem_euclid(86_400_000_000);
    let (seconds, micros) = (rest / 1_000_000, rest % 1_000_000);
    let mut fields = Vec::new();
    if days != 0 {
        fields.push(format!("days={days}"));
    }
    if seconds != 0 {
        fields.push(format!("seconds={seconds}"));
    }
    if micros != 0 {
        fields.push(format!("microseconds={micros}"));
    }
    if fields.is_empty() {
        "datetime.timedelta(0)".into()
    } else {
        format!("datetime.timedelta({})", fields.join(", "))
    }
}

/// `datetime.datetime.fromisoformat(s)` as epoch microseconds (naive values as UTC).
fn fromisoformat(s: &str) -> JResult<i128> {
    let invalid = || {
        JErr::value_error(format!(
            "Invalid isoformat string: {}",
            drc_core::pystr::repr(s)
        ))
    };
    let mut chars: Vec<char> = s.chars().collect();
    if chars.len() < 7 {
        return Err(invalid());
    }
    for pos in [7usize, 8, 10] {
        if pos > chars.len() {
            break;
        }
        if pos < chars.len() && !chars[pos].is_ascii() {
            chars[pos] = 'T';
            break;
        }
    }
    if chars.iter().any(|c| !c.is_ascii()) {
        return Err(invalid());
    }
    let text: String = chars.into_iter().collect();
    let b = Bytes(text.as_bytes());
    let len = text.len();
    let sep = find_separator(&b, len).ok_or_else(invalid)?;
    let (year, month, day) = parse_iso_date(&b, sep).ok_or_else(invalid)?;
    let (mut time, mut offset, mut aware) = ([0i64; 4], 0i64, false);
    if len > sep {
        let (rv, t, off) = parse_iso_time(&b, sep + 1, len - (sep + 1));
        if rv < 0 {
            return Err(invalid());
        }
        time = t;
        aware = rv == 1;
        offset = off;
    }
    if aware && offset.abs() >= 86_400_000_000 {
        return Err(JErr::value_error(format!(
            "offset must be a timedelta strictly between -timedelta(hours=24) and timedelta(hours=24), not {}.",
            timedelta_repr(offset)
        )));
    }
    let dt = make_datetime([
        i128::from(year),
        i128::from(month),
        i128::from(day),
        i128::from(time[0]),
        i128::from(time[1]),
        i128::from(time[2]),
        i128::from(time[3]),
    ])?;
    Ok(dt.epoch_micros() - i128::from(offset))
}

/// `datetime.datetime.strptime(s, "%Y")` as epoch microseconds.
fn strptime_year(s: &str) -> JResult<i128> {
    let chars: Vec<char> = s.chars().collect();
    let mut year = 0i64;
    let ok = chars.len() >= 4
        && chars[..4].iter().all(|&c| match decimal_value(c) {
            Some(d) => {
                year = year * 10 + i64::from(d);
                true
            }
            None => false,
        });
    if !ok {
        return Err(JErr::value_error(format!(
            "time data {} does not match format '%Y'",
            drc_core::pystr::repr(s)
        )));
    }
    if chars.len() > 4 {
        let rest: String = chars[4..].iter().collect();
        return Err(JErr::value_error(format!(
            "unconverted data remains: {rest}"
        )));
    }
    let dt = make_datetime([i128::from(year), 1, 1, 0, 0, 0, 0])?;
    Ok(dt.epoch_micros())
}

/// `Functions.datetime_to_millis`.
pub(crate) fn to_millis(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let timestamp = arg(args, 0);
    if timestamp.is_undef() {
        return Ok(JV::Undef);
    }
    // A JSON null timestamp or picture fails like the reference implementation.
    let timestamp = timestamp.as_str();
    let picture = arg(args, 1);
    if matches!(picture, JV::Null) {
        return Err(null_has_no_len());
    }
    if let Some(picture) = picture.as_str() {
        return parse_datetime(timestamp, picture);
    }
    let Some(timestamp) = timestamp else {
        // `is_numeric(NULL_VALUE)` iterates over it.
        return Err(JErr::type_error("'NullValue' object is not iterable"));
    };
    let numeric = !timestamp.is_empty() && timestamp.chars().all(is_digit);
    let micros = if numeric {
        strptime_year(timestamp)?
    } else {
        fromisoformat(timestamp)?
    };
    number::py_int_of_float(timestamp_seconds(micros) * 1000.0)
}

fn from_millis_impl(millis: &BigInt, picture: &JV, timezone: &JV) -> JResult<JV> {
    // JSON nulls fail where the reference uses them: `int(timezone)`, then `len(picture)`.
    if matches!(timezone, JV::Null) {
        py_int(timezone)?;
    }
    if matches!(picture, JV::Null) {
        return Err(null_has_no_len());
    }
    Ok(JV::string(format_datetime(
        millis,
        picture.as_str(),
        timezone.as_str(),
    )?))
}

/// `Functions.datetime_from_millis`.
pub(crate) fn from_millis(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let millis = arg(args, 0);
    if millis.is_undef() {
        return Ok(JV::Undef);
    }
    from_millis_impl(&py_int(millis)?, arg(args, 1), arg(args, 2))
}

/// `Functions.now`.
pub(crate) fn now(ev: &Ev, args: &[JV]) -> JResult<JV> {
    from_millis_impl(&BigInt::from_i64(ev.timestamp), arg(args, 0), arg(args, 1))
}

/// `Functions.millis`.
pub(crate) fn millis(ev: &Ev, _args: &[JV]) -> JResult<JV> {
    Ok(JV::Int(ev.timestamp))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fi(v: i64, p: &str) -> String {
        format_integer(&BigInt::from_i64(v), p).unwrap()
    }

    fn fdt(ms: i64, p: Option<&str>, tz: Option<&str>) -> String {
        format_datetime(&BigInt::from_i64(ms), p, tz).unwrap()
    }

    fn iso_ms(s: &str) -> Result<i64, String> {
        fromisoformat(s)
            .map(|us| (timestamp_seconds(us) * 1000.0) as i64)
            .map_err(|e| e.message.clone())
    }

    #[test]
    fn integer_pictures() {
        assert_eq!(
            fi(1_234_567_890, "#\u{30fb}##0\u{30fb}000"),
            "1234\u{30fb}567\u{30fb}890"
        );
        assert_eq!(fi(1_234_567_890, "#,##0,000"), "1,234,567,890");
        assert_eq!(fi(5, "#,##,##0"), ",,5");
        assert_eq!(fi(123, "w"), "one hundred and twenty-three");
        assert_eq!(fi(1_000_000, "Ww"), "One Million");
        assert_eq!(fi(21, "w;o"), "twenty-first");
        assert_eq!(fi(111, "0;o"), "111th");
        assert_eq!(fi(-12, "w"), "-twelve");
        assert_eq!(fi(27, "A"), "AA");
        assert_eq!(fi(0, "a"), "");
        assert_eq!(fi(2011, "i"), "mmxi");
        assert_eq!(fi(1234, "#0,"), "1234,");
        let big = BigInt::from_f64_integral(1e20);
        assert_eq!(format_integer(&big, "a").unwrap(), "angwjirsmasvzfv");
        assert_eq!(
            format_integer(&BigInt::from_f64_integral(1e21), "W").unwrap(),
            "ONE BILLION TRILLION"
        );
        assert_eq!(
            format_integer(&BigInt::from_i64(1), "").unwrap_err().code,
            "RuntimeError"
        );
        assert_eq!(
            format_integer(&BigInt::from_i64(1), "0;").unwrap_err().code,
            "IndexError"
        );
    }

    #[test]
    fn integer_parsing() {
        let p = |v: &str, pic: &str| {
            parse_integer(v, pic)
                .map(|b| b.to_string())
                .map_err(|e| e.message.clone())
        };
        assert_eq!(p("1,234", "#,##0").unwrap(), "1234");
        assert_eq!(p("12th", "1;o").unwrap(), "12");
        assert_eq!(p("abc", "a").unwrap(), "731");
        assert_eq!(p("ABC", "a").unwrap(), "-21765");
        assert_eq!(p("MMXI", "i").unwrap(), "2011");
        assert_eq!(p("one hundred and twenty-three", "w").unwrap(), "123");
        assert_eq!(p("\u{661}\u{662}", "\u{660}").unwrap(), "12");
        assert_eq!(p("1,2", "0 0").unwrap(), "12");
        assert_eq!(p("xyz", "w").unwrap_err(), "'xyz'");
        assert_eq!(
            p("1 2", "0").unwrap_err(),
            "invalid literal for int() with base 10: '1 2'"
        );
    }

    #[test]
    fn datetime_pictures() {
        assert_eq!(fdt(0, None, None), "1970-01-01T00:00:00.000Z");
        assert_eq!(
            fdt(1_000_000_000_000, Some("[w] [W] [X] [x] [d]"), None),
            "1 36 2001 9 252"
        );
        assert_eq!(
            fdt(1_000_000_000_000, Some("[h] [P] [PN]"), None),
            "1 am AM"
        );
        assert_eq!(fdt(1_000_000_000_000, Some("[FNn,3-3]"), None), "Sun");
        assert_eq!(fdt(0, Some("[Z]"), Some("-0530")), "-05:30");
        assert_eq!(fdt(0, Some("[z]"), Some("0530")), "GMT+05:30");
        assert_eq!(fdt(0, Some("[Z0]"), Some("-0530")), "-5:-30");
        assert_eq!(
            fdt(-1, Some("[Y]-[M]-[D] [H]:[m]:[s].[f]"), None),
            "1969-12-31 23:59:59.999"
        );
        assert_eq!(fdt(0, Some("[Y] [[ ]] ]] [M]"), None), "1970 [ ] ] 1");
        assert_eq!(fdt(0, Some("[ M n ]"), None), "january");
        assert_eq!(fdt(0, Some("[Y,2]"), None), "70");
        assert_eq!(fdt(0, Some("[Y] [C] [E] [Q1]"), None), "1970 ISO ISO ");
        assert_eq!(fdt(1_700_000_000_123, Some("[f]"), None), "123");
        let err = |p: &str| {
            format_datetime(&BigInt::zero(), Some(p), None)
                .unwrap_err()
                .message
                .clone()
        };
        assert_eq!(
            err("[Mn,3]"),
            "'>' not supported between instances of 'int' and 'NoneType'"
        );
        assert_eq!(err("[]"), "string index out of range");
        assert_eq!(err("[Q]"), "'Q'");
        assert_eq!(err("[Y"), ERR_NO_CLOSING_BRACKET);
    }

    #[test]
    fn timestamp_ranges() {
        let err = |ms: f64| {
            format_datetime(&BigInt::from_f64_integral(ms), None, None)
                .unwrap_err()
                .message
                .clone()
        };
        assert_eq!(
            err(1e20),
            "[Errno 75] Value too large for defined data type"
        );
        assert_eq!(err(253_402_300_800_000.0), "year 10000 is out of range");
        assert_eq!(err(-62_135_596_800_001.0), "year 0 is out of range");
        assert_eq!(err(1e17), "year 3170843 is out of range");
        assert_eq!(err(1e30), "timestamp out of range for platform time_t");
    }

    #[test]
    fn iso_parsing() {
        assert_eq!(iso_ms("2011-11-04\u{fc}00:05:23"), Ok(1_320_365_123_000));
        assert_eq!(iso_ms("2011-11-04T00:05:23:45"), Ok(1_320_365_123_450));
        assert_eq!(iso_ms("2020-W53-7"), Ok(1_609_632_000_000));
        assert_eq!(
            iso_ms("2011-11-04 00:05:23.1234567Z"),
            Ok(1_320_365_123_123)
        );
        assert_eq!(iso_ms("20111104T000523"), Ok(1_320_365_123_000));
        assert_eq!(
            iso_ms("2011-11-04T00:05:23-00:00:01.5"),
            Ok(1_320_365_124_500)
        );
        assert_eq!(iso_ms("2011W01110"), Ok(1_294_048_800_000));
        assert_eq!(
            iso_ms("2011-11-04T00:05:23+01:00:00.123456789"),
            Ok(1_320_361_522_876)
        );
        assert_eq!(iso_ms("0001-01-01T00:00-01:00"), Ok(-62_135_593_200_000));
        assert!(iso_ms("2011W0110").is_err());
        assert!(iso_ms("2011-W53").is_err());
        assert!(iso_ms("2011-11-04T12:30:00.5:1").is_err());
        assert_eq!(
            iso_ms("2011-02-30"),
            Err("day is out of range for month".into())
        );
        assert_eq!(
            iso_ms("2011-11-04T12:30-24:00"),
            Err("offset must be a timedelta strictly between -timedelta(hours=24) and timedelta(hours=24), not datetime.timedelta(days=-1).".into())
        );
        assert_eq!(
            strptime_year("12345").unwrap_err().message,
            "unconverted data remains: 5"
        );
        assert_eq!(
            strptime_year("0000").unwrap_err().message,
            "year 0 is out of range"
        );
    }

    #[test]
    fn grouping_matches_the_insertion_loops() {
        fn naive_regular(chars: &[char], position: i64, sep: char) -> Vec<char> {
            let mut out = chars.to_vec();
            let n = ((out.len() as f64 - 1.0) / position as f64) as i64;
            let mut i = n;
            while i > 0 {
                let pos = out.len() as i64 - i * position;
                insert_at(&mut out, pos, sep);
                i -= 1;
            }
            out
        }
        fn naive_irregular(chars: &[char], seps: &[(i64, char)]) -> Vec<char> {
            let mut out = chars.to_vec();
            for &(position, sep) in seps.iter().rev() {
                let pos = out.len() as i64 - position;
                insert_at(&mut out, pos, sep);
            }
            out
        }
        let mut state = 12345u64;
        let mut next = |m: u64| {
            state = state
                .wrapping_mul(6364136223846793005)
                .wrapping_add(1442695040888963407);
            (state >> 33) % m
        };
        for _ in 0..3000 {
            let len = next(12) as usize;
            let chars: Vec<char> = (0..len)
                .map(|i| char::from(b'0' + (i % 10) as u8))
                .collect();
            let position = next(5) as i64 + 1;
            assert_eq!(
                group_regular(&chars, position, ','),
                naive_regular(&chars, position, ',')
            );
            let count = next(6) as usize;
            let mut positions: Vec<i64> = (0..count).map(|_| next(16) as i64).collect();
            positions.sort_unstable();
            let seps: Vec<(i64, char)> = positions
                .iter()
                .enumerate()
                .map(|(i, &p)| (p, if i % 2 == 0 { '.' } else { ',' }))
                .collect();
            assert_eq!(
                group_irregular(chars.clone(), &seps),
                naive_irregular(&chars, &seps),
                "{seps:?} {len}"
            );
        }
    }

    #[test]
    fn picture_parsing() {
        let p = |ts: &str, pic: &str| match parse_datetime(Some(ts), pic) {
            Ok(JV::Int(i)) => Ok(Some(i)),
            Ok(_) => Ok(None),
            Err(e) => Err(e.message.clone()),
        };
        assert_eq!(
            p("11/04/2011 3:15pm", "[M]/[D]/[Y] [h]:[m][P]"),
            Ok(Some(1_320_419_700_000))
        );
        assert_eq!(
            p("2011-11-04T10:00+05:30", "[Y]-[M]-[D]T[H]:[m][Z]"),
            Ok(Some(1_320_381_000_000))
        );
        assert_eq!(p("January 2011", "[MNn] [Y]"), Ok(Some(1_293_840_000_000)));
        assert_eq!(p("2018-185", "[Y]-[d]"), Ok(Some(1_530_662_400_000)));
        assert_eq!(p("Twenty Eleven", "[YW]"), Ok(Some(-61_188_912_000_000)));
        assert_eq!(p("2011x11x04", "[Y].[M].[D]"), Ok(Some(1_320_364_800_000)));
        assert_eq!(p("2011-11-04", "[Y] ([M]) [D]"), Ok(None));
        assert_eq!(p("jan 2011", "[MNn] [Y]"), Err("'jan'".into()));
        assert_eq!(p("5 2011", "[m] [Y]"), Err(ERR_MISSING_FORMAT.into()));
    }
}
