//! JSON codec compatible with Python's `json.loads` / `json.dumps`.
//!
//! Parsing semantics deliberately follow CPython: `NaN`, `Infinity` and
//! `-Infinity` literals are accepted, duplicate object keys keep the position
//! of the first occurrence with the value of the last, and integers of any
//! size are preserved exactly (`Int` or `BigInt`).

use std::fmt::Write as _;
use std::sync::Arc;

use crate::pyfloat;
use crate::value::{Map, Opaque, Value, new_map};

/// Maximum container nesting accepted by the codec (CPython's default recursion budget).
pub const MAX_DEPTH: usize = 1000;

/// JSON decode failure with CPython-style location information.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
#[error("{msg}: line {line} column {column} (char {pos})")]
pub struct JsonError {
    pub msg: String,
    /// Character (not byte) offset of the failure.
    pub pos: usize,
    pub line: usize,
    pub column: usize,
}

struct Parser<'a> {
    src: &'a str,
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> Parser<'a> {
    fn err(&self, msg: &str, at: usize) -> JsonError {
        let prefix = &self.src[..at.min(self.src.len())];
        let pos = prefix.chars().count();
        let line = prefix.bytes().filter(|b| *b == b'\n').count() + 1;
        let column = match prefix.rfind('\n') {
            Some(i) => prefix[i + 1..].chars().count() + 1,
            None => pos + 1,
        };
        JsonError {
            msg: msg.to_owned(),
            pos,
            line,
            column,
        }
    }

    fn skip_ws(&mut self) {
        while let Some(b) = self.bytes.get(self.pos) {
            if matches!(b, b' ' | b'\t' | b'\n' | b'\r') {
                self.pos += 1;
            } else {
                break;
            }
        }
    }

    fn value(&mut self, depth: usize) -> Result<Value, JsonError> {
        let Some(&b) = self.bytes.get(self.pos) else {
            return Err(self.err("Expecting value", self.pos));
        };
        match b {
            b'"' => {
                let start = self.pos;
                self.pos += 1;
                Ok(Value::Str(self.string(start)?))
            }
            b'{' => self.object(depth),
            b'[' => self.array(depth),
            b'n' if self.bytes[self.pos..].starts_with(b"null") => {
                self.pos += 4;
                Ok(Value::Null)
            }
            b't' if self.bytes[self.pos..].starts_with(b"true") => {
                self.pos += 4;
                Ok(Value::Bool(true))
            }
            b'f' if self.bytes[self.pos..].starts_with(b"false") => {
                self.pos += 5;
                Ok(Value::Bool(false))
            }
            b'N' if self.bytes[self.pos..].starts_with(b"NaN") => {
                self.pos += 3;
                Ok(Value::Float(f64::NAN))
            }
            b'I' if self.bytes[self.pos..].starts_with(b"Infinity") => {
                self.pos += 8;
                Ok(Value::Float(f64::INFINITY))
            }
            b'-' if self.bytes[self.pos..].starts_with(b"-Infinity") => {
                self.pos += 9;
                Ok(Value::Float(f64::NEG_INFINITY))
            }
            b'-' | b'0'..=b'9' => self.number(),
            _ => Err(self.err("Expecting value", self.pos)),
        }
    }

    fn number(&mut self) -> Result<Value, JsonError> {
        let start = self.pos;
        let mut i = self.pos;
        if self.bytes.get(i) == Some(&b'-') {
            i += 1;
        }
        match self.bytes.get(i) {
            Some(b'1'..=b'9') => {
                while matches!(self.bytes.get(i), Some(b'0'..=b'9')) {
                    i += 1;
                }
            }
            Some(b'0') => i += 1,
            _ => return Err(self.err("Expecting value", start)),
        }
        let mut is_float = false;
        if self.bytes.get(i) == Some(&b'.') && matches!(self.bytes.get(i + 1), Some(b'0'..=b'9')) {
            i += 1;
            while matches!(self.bytes.get(i), Some(b'0'..=b'9')) {
                i += 1;
            }
            is_float = true;
        }
        if matches!(self.bytes.get(i), Some(b'e' | b'E')) {
            let mut j = i + 1;
            if matches!(self.bytes.get(j), Some(b'+' | b'-')) {
                j += 1;
            }
            if matches!(self.bytes.get(j), Some(b'0'..=b'9')) {
                while matches!(self.bytes.get(j), Some(b'0'..=b'9')) {
                    j += 1;
                }
                i = j;
                is_float = true;
            }
        }
        let text = &self.src[start..i];
        self.pos = i;
        if is_float {
            Ok(Value::Float(
                text.parse::<f64>()
                    .map_err(|_| self.err("Expecting value", start))?,
            ))
        } else {
            Ok(int_from_digits(text))
        }
    }

    /// Parse a string body; `self.pos` points just past the opening quote.
    fn string(&mut self, quote_pos: usize) -> Result<Arc<str>, JsonError> {
        let mut out = String::new();
        let mut run_start = self.pos;
        loop {
            let Some(&b) = self.bytes.get(self.pos) else {
                return Err(self.err("Unterminated string starting at", quote_pos));
            };
            match b {
                b'"' => {
                    out.push_str(&self.src[run_start..self.pos]);
                    self.pos += 1;
                    return Ok(Arc::from(out));
                }
                b'\\' => {
                    out.push_str(&self.src[run_start..self.pos]);
                    let esc_at = self.pos;
                    self.pos += 1;
                    let Some(&e) = self.bytes.get(self.pos) else {
                        return Err(self.err("Unterminated string starting at", quote_pos));
                    };
                    self.pos += 1;
                    match e {
                        b'"' => out.push('"'),
                        b'\\' => out.push('\\'),
                        b'/' => out.push('/'),
                        b'b' => out.push('\u{8}'),
                        b'f' => out.push('\u{c}'),
                        b'n' => out.push('\n'),
                        b'r' => out.push('\r'),
                        b't' => out.push('\t'),
                        b'u' => {
                            let first = self.hex4(esc_at)?;
                            let ch = if (0xD800..=0xDBFF).contains(&first)
                                && self.bytes[self.pos..].starts_with(b"\\u")
                            {
                                let save = self.pos;
                                self.pos += 2;
                                let second = self.hex4(save)?;
                                if (0xDC00..=0xDFFF).contains(&second) {
                                    let cp = 0x10000 + ((first - 0xD800) << 10) + (second - 0xDC00);
                                    char::from_u32(cp)
                                } else {
                                    return Err(self.err(
                                        "Lone surrogate escape is not representable",
                                        esc_at,
                                    ));
                                }
                            } else {
                                char::from_u32(first)
                            };
                            match ch {
                                Some(c) => out.push(c),
                                None => {
                                    return Err(self.err(
                                        "Lone surrogate escape is not representable",
                                        esc_at,
                                    ));
                                }
                            }
                        }
                        _ => return Err(self.err("Invalid \\escape", esc_at)),
                    }
                    run_start = self.pos;
                }
                0..=0x1F => return Err(self.err("Invalid control character at", self.pos)),
                _ => self.pos += 1,
            }
        }
    }

    fn hex4(&mut self, esc_at: usize) -> Result<u32, JsonError> {
        let Some(slice) = self.bytes.get(self.pos..self.pos + 4) else {
            return Err(self.err("Invalid \\uXXXX escape", esc_at + 1));
        };
        let mut v = 0u32;
        for &b in slice {
            let d = match b {
                b'0'..=b'9' => b - b'0',
                b'a'..=b'f' => b - b'a' + 10,
                b'A'..=b'F' => b - b'A' + 10,
                _ => return Err(self.err("Invalid \\uXXXX escape", esc_at + 1)),
            };
            v = (v << 4) | u32::from(d);
        }
        self.pos += 4;
        Ok(v)
    }

    fn object(&mut self, depth: usize) -> Result<Value, JsonError> {
        if depth >= MAX_DEPTH {
            return Err(self.err(
                "maximum recursion depth exceeded while decoding a JSON object",
                self.pos,
            ));
        }
        self.pos += 1;
        let mut map = new_map();
        self.skip_ws();
        match self.bytes.get(self.pos) {
            Some(b'}') => {
                self.pos += 1;
                return Ok(Value::object(map));
            }
            Some(b'"') => {}
            _ => {
                return Err(self.err(
                    "Expecting property name enclosed in double quotes",
                    self.pos,
                ));
            }
        }
        loop {
            let key_start = self.pos;
            self.pos += 1;
            let key = self.string(key_start)?;
            self.skip_ws();
            if self.bytes.get(self.pos) != Some(&b':') {
                return Err(self.err("Expecting ':' delimiter", self.pos));
            }
            self.pos += 1;
            self.skip_ws();
            let v = self.value(depth + 1)?;
            map.insert(key, v);
            self.skip_ws();
            match self.bytes.get(self.pos) {
                Some(b'}') => {
                    self.pos += 1;
                    return Ok(Value::object(map));
                }
                Some(b',') => {
                    self.pos += 1;
                    self.skip_ws();
                    if self.bytes.get(self.pos) != Some(&b'"') {
                        return Err(self.err(
                            "Expecting property name enclosed in double quotes",
                            self.pos,
                        ));
                    }
                }
                _ => return Err(self.err("Expecting ',' delimiter", self.pos)),
            }
        }
    }

    fn array(&mut self, depth: usize) -> Result<Value, JsonError> {
        if depth >= MAX_DEPTH {
            return Err(self.err(
                "maximum recursion depth exceeded while decoding a JSON array",
                self.pos,
            ));
        }
        self.pos += 1;
        let mut items = Vec::new();
        self.skip_ws();
        if self.bytes.get(self.pos) == Some(&b']') {
            self.pos += 1;
            return Ok(Value::array(items));
        }
        loop {
            self.skip_ws();
            items.push(self.value(depth + 1)?);
            self.skip_ws();
            match self.bytes.get(self.pos) {
                Some(b']') => {
                    self.pos += 1;
                    return Ok(Value::array(items));
                }
                Some(b',') => self.pos += 1,
                _ => return Err(self.err("Expecting ',' delimiter", self.pos)),
            }
        }
    }
}

/// Convert canonical integer digits (optional `-`) into `Int` or `BigInt`.
fn int_from_digits(text: &str) -> Value {
    match text.parse::<i64>() {
        Ok(i) => Value::Int(i),
        Err(_) => Value::BigInt(Arc::from(text)),
    }
}

/// Parse JSON text (Python `json.loads` semantics).
pub fn parse(src: &str) -> Result<Value, JsonError> {
    let mut p = Parser {
        src,
        bytes: src.as_bytes(),
        pos: 0,
    };
    p.skip_ws();
    let v = p.value(0)?;
    p.skip_ws();
    if p.pos != p.bytes.len() {
        return Err(p.err("Extra data", p.pos));
    }
    Ok(v)
}

/// Parse UTF-8 JSON bytes (a leading UTF-8 BOM is skipped, as `json.loads(bytes)` does).
pub fn parse_bytes(bytes: &[u8]) -> Result<Value, JsonError> {
    let bytes = bytes.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(bytes);
    match std::str::from_utf8(bytes) {
        Ok(s) => parse(s),
        Err(e) => Err(JsonError {
            msg: format!("Invalid UTF-8 in JSON document ({e})"),
            pos: e.valid_up_to(),
            line: 1,
            column: e.valid_up_to() + 1,
        }),
    }
}

/// Options mirroring the subset of `json.dumps` keyword arguments used by the platform.
#[derive(Debug, Clone)]
pub struct DumpOptions {
    pub ensure_ascii: bool,
    pub sort_keys: bool,
    pub item_separator: &'static str,
    pub key_separator: &'static str,
    pub allow_nan: bool,
    pub indent: Option<usize>,
}

impl DumpOptions {
    /// `json.dumps(value)` defaults.
    #[must_use]
    pub const fn python_default() -> Self {
        Self {
            ensure_ascii: true,
            sort_keys: false,
            item_separator: ", ",
            key_separator: ": ",
            allow_nan: true,
            indent: None,
        }
    }

    /// `json.dumps(value, separators=(",", ":"), ensure_ascii=False)`.
    #[must_use]
    pub const fn compact_unicode() -> Self {
        Self {
            ensure_ascii: false,
            sort_keys: false,
            item_separator: ",",
            key_separator: ":",
            allow_nan: true,
            indent: None,
        }
    }
}

/// Encodes host-language opaque scalars (for example `datetime`) into JSON text.
pub trait OpaqueEncoder {
    /// Append the JSON representation of `opaque` to `out`.
    fn encode_opaque(&mut self, opaque: &Opaque, out: &mut String) -> Result<(), String>;
}

/// Encoder that rejects opaque values (`TypeError: Object of type X is not JSON serializable`).
pub struct RejectOpaque;

impl OpaqueEncoder for RejectOpaque {
    fn encode_opaque(&mut self, opaque: &Opaque, _out: &mut String) -> Result<(), String> {
        Err(format!(
            "Object of type {} is not JSON serializable",
            opaque.type_name
        ))
    }
}

/// JSON encode failure.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
#[error("{0}")]
pub struct DumpError(pub String);

/// Serialize `value` like `json.dumps`.
pub fn dumps(
    value: &Value,
    opts: &DumpOptions,
    encoder: &mut dyn OpaqueEncoder,
) -> Result<String, DumpError> {
    let mut out = String::new();
    write_value(&mut out, value, opts, encoder, 0)?;
    Ok(out)
}

fn write_value(
    out: &mut String,
    value: &Value,
    opts: &DumpOptions,
    enc: &mut dyn OpaqueEncoder,
    level: usize,
) -> Result<(), DumpError> {
    if level > MAX_DEPTH {
        return Err(DumpError(
            "maximum recursion depth exceeded while encoding a JSON object".into(),
        ));
    }
    match value {
        Value::Null => out.push_str("null"),
        Value::Bool(true) => out.push_str("true"),
        Value::Bool(false) => out.push_str("false"),
        Value::Int(i) => {
            let _ = write!(out, "{i}");
        }
        Value::BigInt(s) => out.push_str(s),
        Value::Float(f) => {
            if !f.is_finite() && !opts.allow_nan {
                return Err(DumpError(format!(
                    "Out of range float values are not JSON compliant: {}",
                    pyfloat::repr(*f)
                )));
            }
            out.push_str(&pyfloat::json_float(*f));
        }
        Value::Str(s) => write_string(out, s, opts.ensure_ascii),
        Value::Array(items) => {
            if items.is_empty() {
                out.push_str("[]");
                return Ok(());
            }
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    separator(out, opts, level + 1, true);
                } else if let Some(n) = opts.indent {
                    newline_indent(out, n, level + 1);
                }
                write_value(out, item, opts, enc, level + 1)?;
            }
            if let Some(n) = opts.indent {
                newline_indent(out, n, level);
            }
            out.push(']');
        }
        Value::Object(map) => {
            if map.is_empty() {
                out.push_str("{}");
                return Ok(());
            }
            out.push('{');
            let mut write_entry =
                |out: &mut String, i: usize, k: &str, v: &Value| -> Result<(), DumpError> {
                    if i > 0 {
                        separator(out, opts, level + 1, false);
                    } else if let Some(n) = opts.indent {
                        newline_indent(out, n, level + 1);
                    }
                    write_string(out, k, opts.ensure_ascii);
                    out.push_str(opts.key_separator);
                    write_value(out, v, opts, enc, level + 1)
                };
            if opts.sort_keys {
                let mut entries: Vec<(&Arc<str>, &Value)> = map.iter().collect();
                entries.sort_by(|a, b| a.0.cmp(b.0));
                for (i, (k, v)) in entries.into_iter().enumerate() {
                    write_entry(out, i, k, v)?;
                }
            } else {
                for (i, (k, v)) in map.iter().enumerate() {
                    write_entry(out, i, k, v)?;
                }
            }
            if let Some(n) = opts.indent {
                newline_indent(out, n, level);
            }
            out.push('}');
        }
        Value::Opaque(o) => enc.encode_opaque(o, out).map_err(DumpError)?,
    }
    Ok(())
}

fn separator(out: &mut String, opts: &DumpOptions, level: usize, _array: bool) {
    match opts.indent {
        Some(n) => {
            // Python drops the trailing space of ", " when indenting.
            out.push_str(opts.item_separator.trim_end());
            newline_indent(out, n, level);
        }
        None => out.push_str(opts.item_separator),
    }
}

fn newline_indent(out: &mut String, indent: usize, level: usize) {
    out.push('\n');
    for _ in 0..indent * level {
        out.push(' ');
    }
}

/// Append a JSON string literal for `s` (Python `json.dumps` escaping rules).
pub fn write_string(out: &mut String, s: &str, ensure_ascii: bool) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c if ensure_ascii && !c.is_ascii() => {
                let cp = c as u32;
                if cp > 0xFFFF {
                    let v = cp - 0x10000;
                    let _ = write!(
                        out,
                        "\\u{:04x}\\u{:04x}",
                        0xD800 | (v >> 10),
                        0xDC00 | (v & 0x3FF)
                    );
                } else {
                    let _ = write!(out, "\\u{cp:04x}");
                }
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// Convenience: `json.dumps(v, separators=(",", ":"), ensure_ascii=False)`.
pub fn dumps_compact(value: &Value) -> Result<String, DumpError> {
    dumps(value, &DumpOptions::compact_unicode(), &mut RejectOpaque)
}

/// Build a [`Map`]-backed object from pairs (test and construction helper).
#[must_use]
pub fn object_from_pairs<I, K>(pairs: I) -> Value
where
    I: IntoIterator<Item = (K, Value)>,
    K: AsRef<str>,
{
    let mut m: Map = new_map();
    for (k, v) in pairs {
        m.insert(Arc::from(k.as_ref()), v);
    }
    Value::object(m)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn dumps_default(v: &Value) -> String {
        dumps(v, &DumpOptions::python_default(), &mut RejectOpaque).unwrap()
    }

    #[test]
    fn parses_scalars_and_big_ints_exactly() {
        assert_eq!(parse("null").unwrap(), Value::Null);
        assert_eq!(parse("-0").unwrap(), Value::Int(0));
        assert_eq!(
            parse("9007199254740993").unwrap(),
            Value::Int(9_007_199_254_740_993)
        );
        assert_eq!(
            parse("123456789012345678901234567890").unwrap(),
            Value::BigInt(Arc::from("123456789012345678901234567890"))
        );
        assert!(matches!(parse("1e400").unwrap(), Value::Float(f) if f.is_infinite()));
        assert!(matches!(parse("NaN").unwrap(), Value::Float(f) if f.is_nan()));
        assert_eq!(parse("-Infinity").unwrap(), Value::Float(f64::NEG_INFINITY));
    }

    #[test]
    fn rejects_what_python_rejects() {
        for bad in [
            "",
            "01",
            "[1,]",
            "{\"a\":1,}",
            "{'a':1}",
            "[1 2]",
            "\"\t\"",
            "1.",
            "nul",
            "[1] x",
            "\"\\x\"",
        ] {
            assert!(parse(bad).is_err(), "{bad:?} should fail");
        }
    }

    #[test]
    fn accepts_exponent_edge_cases_like_python() {
        // "1e" parses the integer 1 and then fails on trailing data, as in CPython.
        assert!(parse("1e").is_err());
        assert_eq!(parse("1E2").unwrap(), Value::Float(100.0));
        assert_eq!(parse("-1.5e-2").unwrap(), Value::Float(-0.015));
    }

    #[test]
    fn duplicate_keys_keep_first_position_last_value() {
        let v = parse(r#"{"a":1,"b":2,"a":3}"#).unwrap();
        let keys: Vec<_> = v
            .as_object()
            .unwrap()
            .keys()
            .map(|k| k.to_string())
            .collect();
        assert_eq!(keys, ["a", "b"]);
        assert_eq!(v.get("a"), Some(&Value::Int(3)));
    }

    #[test]
    fn surrogate_pairs_decode_and_lone_surrogates_error() {
        assert_eq!(parse(r#""\ud83d\ude00""#).unwrap(), Value::str("😀"));
        assert!(parse(r#""\ud83d""#).is_err());
    }

    #[test]
    fn dumps_matches_python_defaults() {
        let v = parse(r#"{"a":[1,2.5,"é😀"],"b":null,"c":{}}"#).unwrap();
        assert_eq!(
            dumps_default(&v),
            r#"{"a": [1, 2.5, "\u00e9\ud83d\ude00"], "b": null, "c": {}}"#
        );
        assert_eq!(
            dumps_compact(&v).unwrap(),
            r#"{"a":[1,2.5,"é😀"],"b":null,"c":{}}"#
        );
    }

    #[test]
    fn dumps_floats_and_nan_like_python() {
        let v = Value::array(vec![
            Value::Float(1e16),
            Value::Float(f64::NAN),
            Value::Float(0.1),
        ]);
        assert_eq!(dumps_default(&v), "[1e+16, NaN, 0.1]");
        let strict = DumpOptions {
            allow_nan: false,
            ..DumpOptions::python_default()
        };
        assert!(dumps(&v, &strict, &mut RejectOpaque).is_err());
    }

    #[test]
    fn indent_and_sort_keys() {
        let v = parse(r#"{"b":1,"a":[1,2]}"#).unwrap();
        let o = DumpOptions {
            sort_keys: true,
            indent: Some(2),
            ..DumpOptions::python_default()
        };
        assert_eq!(
            dumps(&v, &o, &mut RejectOpaque).unwrap(),
            "{\n  \"a\": [\n    1,\n    2\n  ],\n  \"b\": 1\n}"
        );
    }
}
