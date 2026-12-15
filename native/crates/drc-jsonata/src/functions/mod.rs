//! Built-in function library (port of `jsonata.functions.Functions`).

pub(crate) mod array;
pub(crate) mod datetime;
pub(crate) mod format;
mod hof;
mod numeric;
pub(crate) mod object;
mod regexfn;
mod string;
mod tables;

use std::collections::HashMap;
use std::sync::{Arc, LazyLock};

use crate::bigint::BigInt;
use crate::error::{JErr, JResult};
use crate::eval::Ev;
use crate::number;
use crate::signature::Signature;
use crate::value::JV;

pub(crate) type Imp = fn(&Ev, &[JV]) -> JResult<JV>;

/// A registered native function (`Jsonata.JNativeFunction`).
pub(crate) struct Builtin {
    /// JSONata name (without `$`).
    pub name: &'static str,
    /// Name of the Python implementation (used in Python error messages).
    pub py_name: &'static str,
    pub sig: &'static str,
    /// Number of positional parameters of the Python implementation.
    pub nargs: usize,
    /// The implementation takes `*args`.
    pub varargs: bool,
    pub imp: Imp,
}

impl std::fmt::Debug for Builtin {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Builtin").field("name", &self.name).finish()
    }
}

macro_rules! b {
    ($name:literal, $py:literal, $sig:literal, $nargs:literal, $imp:expr) => {
        Builtin {
            name: $name,
            py_name: $py,
            sig: $sig,
            nargs: $nargs,
            varargs: false,
            imp: $imp,
        }
    };
}

static BUILTINS: &[Builtin] = &[
    b!("sum", "sum", "<a<n>:n>", 1, numeric::sum),
    b!("count", "count", "<a:n>", 1, numeric::count),
    b!("max", "max", "<a<n>:n>", 1, numeric::max),
    b!("min", "min", "<a<n>:n>", 1, numeric::min),
    b!("average", "average", "<a<n>:n>", 1, numeric::average),
    b!("string", "string", "<x-b?:s>", 2, string::string),
    b!("substring", "substring", "<s-nn?:s>", 3, string::substring),
    b!(
        "substringBefore",
        "substring_before",
        "<s-s:s>",
        2,
        string::substring_before
    ),
    b!(
        "substringAfter",
        "substring_after",
        "<s-s:s>",
        2,
        string::substring_after
    ),
    b!("lowercase", "lowercase", "<s-:s>", 1, string::lowercase),
    b!("uppercase", "uppercase", "<s-:s>", 1, string::uppercase),
    b!("length", "length", "<s-:n>", 1, string::length),
    b!("trim", "trim", "<s-:s>", 1, string::trim),
    b!("pad", "pad", "<s-ns?:s>", 3, string::pad),
    b!("match", "match_", "<s-f<s:o>n?:a<o>>", 3, regexfn::match_),
    b!("contains", "contains", "<s-(sf):b>", 2, regexfn::contains),
    b!(
        "replace",
        "replace",
        "<s-(sf)(sf)n?:s>",
        4,
        regexfn::replace
    ),
    b!("split", "split", "<s-(sf)n?:a<s>>", 3, regexfn::split),
    b!("join", "join", "<a<s>s?:s>", 2, string::join),
    b!(
        "formatNumber",
        "format_number",
        "<n-so?:s>",
        3,
        format::format_number
    ),
    b!(
        "formatBase",
        "format_base",
        "<n-n?:s>",
        2,
        format::format_base
    ),
    b!(
        "formatInteger",
        "format_integer",
        "<n-s:s>",
        2,
        datetime::format_integer_fn
    ),
    b!(
        "parseInteger",
        "parse_integer",
        "<s-s:n>",
        2,
        datetime::parse_integer_fn
    ),
    b!("number", "number", "<(nsb)-:n>", 1, numeric::number),
    b!("floor", "floor", "<n-:n>", 1, numeric::floor),
    b!("ceil", "ceil", "<n-:n>", 1, numeric::ceil),
    b!("round", "round", "<n-n?:n>", 2, numeric::round),
    b!("abs", "abs", "<n-:n>", 1, numeric::abs),
    b!("sqrt", "sqrt", "<n-:n>", 1, numeric::sqrt),
    b!("power", "power", "<n-n:n>", 2, numeric::power),
    b!("random", "random", "<:n>", 0, numeric::random),
    b!("boolean", "to_boolean", "<x-:b>", 1, numeric::boolean),
    b!("not", "not_", "<x-:b>", 1, numeric::not),
    b!("map", "map", "<af>", 2, hof::map),
    Builtin {
        name: "zip",
        py_name: "zip",
        sig: "<a+>",
        nargs: 1,
        varargs: true,
        imp: array::zip,
    },
    b!("filter", "filter", "<af>", 2, hof::filter),
    b!("single", "single", "<af?>", 2, hof::single),
    b!("reduce", "fold_left", "<afj?:j>", 3, hof::reduce),
    b!("sift", "sift", "<o-f?:o>", 2, hof::sift),
    b!("keys", "keys", "<x-:a<s>>", 1, object::keys),
    b!("lookup", "lookup", "<x-s:x>", 2, object::lookup),
    b!("append", "append", "<xx:a>", 2, array::append),
    b!("exists", "exists", "<x:b>", 1, object::exists),
    b!("spread", "spread", "<x-:a<o>>", 1, object::spread),
    b!("merge", "merge", "<a<o>:o>", 1, object::merge),
    b!("reverse", "reverse", "<a:a>", 1, array::reverse),
    b!("each", "each", "<o-f:a>", 2, hof::each),
    b!("error", "error", "<s?:x>", 1, object::error),
    b!("assert", "assert_fn", "<bs?:x>", 2, object::assert_fn),
    b!("type", "type", "<x:s>", 1, object::type_of),
    b!("sort", "sort", "<af?:a>", 2, array::sort),
    b!("shuffle", "shuffle", "<a:a>", 1, array::shuffle),
    b!("distinct", "distinct", "<x:x>", 1, array::distinct),
    b!(
        "base64encode",
        "base64encode",
        "<s-:s>",
        1,
        string::base64encode
    ),
    b!(
        "base64decode",
        "base64decode",
        "<s-:s>",
        1,
        string::base64decode
    ),
    b!(
        "encodeUrlComponent",
        "encode_url_component",
        "<s-:s>",
        1,
        string::encode_url_component
    ),
    b!("encodeUrl", "encode_url", "<s-:s>", 1, string::encode_url),
    b!(
        "decodeUrlComponent",
        "decode_url_component",
        "<s-:s>",
        1,
        string::decode_url
    ),
    b!("decodeUrl", "decode_url", "<s-:s>", 1, string::decode_url),
    b!("eval", "function_eval", "<sx?:x>", 2, object::eval),
    b!(
        "toMillis",
        "datetime_to_millis",
        "<s-s?:n>",
        2,
        datetime::to_millis
    ),
    b!(
        "fromMillis",
        "datetime_from_millis",
        "<n-s?s?:s>",
        3,
        datetime::from_millis
    ),
    b!("clone", "function_clone", "<(oa)-:o>", 1, object::clone),
    b!("now", "now", "<s?s?:s>", 2, datetime::now),
    b!("millis", "millis", "<:n>", 0, datetime::millis),
];

static SIGNATURES: LazyLock<HashMap<&'static str, Arc<Signature>>> = LazyLock::new(|| {
    BUILTINS
        .iter()
        .map(|b| {
            (
                b.name,
                Arc::new(Signature::parse(b.sig, Some(b.name)).expect("built-in signature parses")),
            )
        })
        .collect()
});

static INDEX: LazyLock<HashMap<&'static str, &'static Builtin>> =
    LazyLock::new(|| BUILTINS.iter().map(|b| (b.name, b)).collect());

/// Look up a built-in function by its JSONata name.
pub(crate) fn builtin(name: &str) -> Option<&'static Builtin> {
    INDEX.get(name).copied()
}

impl Builtin {
    pub fn signature(&self) -> &Signature {
        &SIGNATURES[self.name]
    }

    pub fn signature_arc(&self) -> Arc<Signature> {
        SIGNATURES[self.name].clone()
    }
}

// ----- argument helpers -----

pub(crate) fn arg(args: &[JV], i: usize) -> &JV {
    args.get(i).unwrap_or(&JV::Undef)
}

/// `raise JException("T0410", -1)` when any argument is `NULL_VALUE`.
pub(crate) fn reject_null(values: &[&JV]) -> JResult<()> {
    if values.iter().any(|v| matches!(v, JV::Null)) {
        Err(JErr::code("T0410", -1))
    } else {
        Ok(())
    }
}

/// Python `int(v)`.
pub(crate) fn py_int(v: &JV) -> JResult<BigInt> {
    match v {
        JV::Int(i) => Ok(BigInt::from_i64(*i)),
        JV::Big(b) => Ok((**b).clone()),
        JV::Float(f) => Ok(crate::value::to_big(&number::py_int_of_float(*f)?)),
        JV::Bool(b) => Ok(BigInt::from_i64(i64::from(*b))),
        JV::Str(s) => py_int_from_str(s),
        other => Err(JErr::type_error(format!(
            "int() argument must be a string, a bytes-like object or a real number, not '{}'",
            other.py_type_name()
        ))),
    }
}

/// Python `int(v)` saturated to `i64`.
pub(crate) fn py_int_i64(v: &JV) -> JResult<i64> {
    let b = py_int(v)?;
    Ok(b.to_i64()
        .unwrap_or(if b.is_negative() { i64::MIN } else { i64::MAX }))
}

/// Value of a Unicode decimal digit (`unicodedata.decimal`).
pub(crate) fn decimal_value(c: char) -> Option<u32> {
    if c.is_ascii_digit() {
        return Some(c as u32 - '0' as u32);
    }
    let cp = c as u32;
    let idx = tables::ND_ZEROS.partition_point(|&z| z <= cp);
    if idx == 0 {
        return None;
    }
    let zero = tables::ND_ZEROS[idx - 1];
    if cp - zero < 10 {
        Some(cp - zero)
    } else {
        None
    }
}

/// `str.isdigit()` for one character.
pub(crate) fn is_digit(c: char) -> bool {
    let cp = c as u32;
    let idx = tables::ISDIGIT.partition_point(|&(lo, _)| lo <= cp);
    idx > 0 && cp <= tables::ISDIGIT[idx - 1].1
}

/// `str.casefold()`.
pub(crate) fn casefold(s: &str) -> String {
    map_chars(s, tables::CASEFOLD)
}

/// `str.upper()`.
pub(crate) fn upper(s: &str) -> String {
    map_chars(s, tables::UPPER)
}

fn map_chars(s: &str, table: &[(u32, &str)]) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        match table.binary_search_by_key(&(c as u32), |&(k, _)| k) {
            Ok(i) => out.push_str(table[i].1),
            Err(_) => out.push(c),
        }
    }
    out
}

/// Python `int(s, base)` for strings (whitespace, sign, underscores, Unicode digits).
pub(crate) fn parse_py_int(s: &str, base: u32) -> Option<BigInt> {
    let (neg, digits) = py_int_digits(s, base)?;
    Some(accumulate_digits(neg, &digits, base))
}

/// Validate a Python `int(s, base)` literal and return its sign and digit values.
fn py_int_digits(s: &str, base: u32) -> Option<(bool, Vec<u32>)> {
    let t = drc_core::pystr::strip(s);
    let (neg, body) = match t.chars().next() {
        Some('-') => (true, &t[1..]),
        Some('+') => (false, &t[1..]),
        _ => (false, t),
    };
    let mut body = body;
    let lower = body.to_ascii_lowercase();
    let prefixed = match base {
        16 => lower.starts_with("0x"),
        8 => lower.starts_with("0o"),
        2 => lower.starts_with("0b"),
        _ => false,
    };
    if prefixed {
        body = &body[2..];
        if let Some(rest) = body.strip_prefix('_') {
            body = rest;
        }
    }
    if body.is_empty() {
        return None;
    }
    let mut digits = Vec::with_capacity(body.len());
    let mut prev_underscore = true;
    for c in body.chars() {
        if c == '_' {
            if prev_underscore {
                return None;
            }
            prev_underscore = true;
            continue;
        }
        let d = match decimal_value(c) {
            Some(d) => d,
            None => match c.to_ascii_lowercase() {
                ch @ 'a'..='z' => ch as u32 - 'a' as u32 + 10,
                _ => return None,
            },
        };
        if d >= base {
            return None;
        }
        digits.push(d);
        prev_underscore = false;
    }
    if prev_underscore || digits.is_empty() {
        return None;
    }
    Some((neg, digits))
}

fn accumulate_digits(neg: bool, digits: &[u32], base: u32) -> BigInt {
    let mut acc = BigInt::zero();
    for &d in digits {
        acc = acc.mul_small(base).add_small(d);
    }
    if neg { acc.negate() } else { acc }
}

/// CPython's default `sys.get_int_max_str_digits()`.
pub(crate) const INT_MAX_STR_DIGITS: usize = 4300;

/// Python `int(s)` (base 10) for strings: `ValueError` for invalid literals and
/// for literals longer than the integer string conversion limit.
pub(crate) fn py_int_from_str(s: &str) -> JResult<BigInt> {
    // CPython validates the literal, then checks the length limit, then converts.
    let Some((neg, digits)) = py_int_digits(s, 10) else {
        return Err(JErr::value_error(format!(
            "invalid literal for int() with base 10: {}",
            drc_core::pystr::repr(s)
        )));
    };
    if digits.len() > INT_MAX_STR_DIGITS {
        return Err(JErr::value_error(format!(
            "Exceeds the limit ({INT_MAX_STR_DIGITS} digits) for integer string conversion: \
             value has {} digits; use sys.set_int_max_str_digits() to increase the limit",
            digits.len()
        )));
    }
    Ok(accumulate_digits(neg, &digits, 10))
}

/// Python `float(s)` for strings; `None` when Python raises ValueError.
pub(crate) fn parse_py_float(s: &str) -> Option<f64> {
    let t = drc_core::pystr::strip(s);
    let mut ascii = String::with_capacity(t.len());
    for c in t.chars() {
        if let Some(d) = decimal_value(c) {
            ascii.push(char::from_digit(d, 10)?);
        } else if c.is_ascii() {
            ascii.push(c);
        } else {
            return None;
        }
    }
    let (sign, body) = match ascii.as_bytes().first() {
        Some(b'-') => ("-", &ascii[1..]),
        Some(b'+') => ("", &ascii[1..]),
        _ => ("", &ascii[..]),
    };
    let lower = body.to_ascii_lowercase();
    match lower.as_str() {
        "inf" | "infinity" => {
            return Some(if sign == "-" {
                f64::NEG_INFINITY
            } else {
                f64::INFINITY
            });
        }
        "nan" => return Some(f64::NAN),
        _ => {}
    }
    // Validate: digits with single underscores between digits, optional fraction and exponent.
    let b = body.as_bytes();
    let mut i = 0;
    let mut clean = String::with_capacity(b.len());
    let digits = |i: &mut usize, clean: &mut String| -> Option<usize> {
        let start = *i;
        let mut count = 0;
        while *i < b.len() {
            let c = b[*i];
            if c.is_ascii_digit() {
                clean.push(c as char);
                count += 1;
                *i += 1;
            } else if c == b'_'
                && *i > start
                && b[*i - 1].is_ascii_digit()
                && b.get(*i + 1).is_some_and(u8::is_ascii_digit)
            {
                *i += 1;
            } else {
                break;
            }
        }
        Some(count)
    };
    let int_digits = digits(&mut i, &mut clean)?;
    let mut frac_digits = 0;
    if i < b.len() && b[i] == b'.' {
        clean.push('.');
        i += 1;
        frac_digits = digits(&mut i, &mut clean)?;
    }
    if int_digits == 0 && frac_digits == 0 {
        return None;
    }
    if i < b.len() && (b[i] == b'e' || b[i] == b'E') {
        clean.push('e');
        i += 1;
        if i < b.len() && (b[i] == b'+' || b[i] == b'-') {
            clean.push(b[i] as char);
            i += 1;
        }
        if digits(&mut i, &mut clean)? == 0 {
            return None;
        }
    }
    if i != b.len() {
        return None;
    }
    format!("{sign}{clean}").parse::<f64>().ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_number_parsing() {
        assert_eq!(parse_py_float(" 1_000.5 "), Some(1000.5));
        assert_eq!(parse_py_float("1__0"), None);
        assert_eq!(parse_py_float(".5e1"), Some(5.0));
        assert_eq!(parse_py_float("5."), Some(5.0));
        assert_eq!(parse_py_float("abc"), None);
        assert_eq!(parse_py_int("ff", 16).unwrap().to_string(), "255");
        assert_eq!(parse_py_int("-1_0", 10).unwrap().to_string(), "-10");
        assert!(parse_py_int("1_", 10).is_none());
    }

    #[test]
    fn unicode_tables() {
        assert_eq!(casefold("Straße"), "strasse");
        assert_eq!(upper("ß"), "SS");
        assert!(is_digit('²'));
        assert_eq!(decimal_value('٣'), Some(3));
        assert_eq!(decimal_value('²'), None);
    }

    #[test]
    fn registry_signatures_parse() {
        for b in BUILTINS {
            let _ = b.signature();
        }
        assert!(builtin("sum").is_some());
        assert!(builtin("nope").is_none());
    }
}
