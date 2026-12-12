//! JSON codec compatible with Python's `json.loads` / `json.dumps`.
//!
//! Parsing follows CPython's C scanner (`Modules/_json.c`) step by step: the
//! same accepted grammar (`NaN`, `Infinity`, `-Infinity` literals), the same
//! surrogate-pair rules for `\u` escapes, the same error messages and the same
//! error positions. Duplicate object keys keep the position of the first
//! occurrence with the value of the last, and integers of any size are
//! preserved exactly.
//!
//! The parser is generic over a [`Builder`], so the same scanner produces Rust
//! [`Value`] trees or host-language objects directly. Input and string output
//! use *generalized UTF-8*: valid UTF-8 that may additionally contain encoded
//! surrogate code points (U+D800..U+DFFF), which is how Python's
//! `str.encode("utf-8", "surrogatepass")` represents strings with lone
//! surrogates. Valid UTF-8 is the common case and stays zero-copy.

use std::fmt::Write as _;
use std::sync::Arc;

use crate::pyfloat;
use crate::value::{Map, Opaque, Value, new_map};

/// Maximum container nesting accepted by the [`Value`] codec.
pub const MAX_DEPTH: usize = 1000;

/// Nesting levels CPython 3.12's `json` C accelerator accepts before raising
/// `RecursionError` when called from a shallow stack (its C recursion budget
/// is 10000 frames; a top-level `json.loads` / `json.dumps` call uses three).
pub const PY_JSON_MAX_DEPTH: usize = 9997;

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

/// A decoded JSON string.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StrRef<'a> {
    /// Ordinary text.
    Utf8(&'a str),
    /// Generalized UTF-8 containing at least one surrogate code point.
    Wtf8(&'a [u8]),
}

/// Receives the values produced by [`parse_with`].
pub trait Builder {
    type Out;
    type Arr;
    type Obj;
    type Key;
    type Err;

    fn null(&mut self) -> Result<Self::Out, Self::Err>;
    fn boolean(&mut self, value: bool) -> Result<Self::Out, Self::Err>;
    /// Canonical integer text (`-?digits`, no leading zeros except `0`/`-0`).
    fn int(&mut self, text: &str) -> Result<Self::Out, Self::Err>;
    fn float(&mut self, value: f64) -> Result<Self::Out, Self::Err>;
    fn string(&mut self, value: StrRef<'_>) -> Result<Self::Out, Self::Err>;
    fn key(&mut self, value: StrRef<'_>) -> Result<Self::Key, Self::Err>;
    fn array(&mut self) -> Result<Self::Arr, Self::Err>;
    fn push(&mut self, array: &mut Self::Arr, value: Self::Out) -> Result<(), Self::Err>;
    fn end_array(&mut self, array: Self::Arr) -> Result<Self::Out, Self::Err>;
    fn object(&mut self) -> Result<Self::Obj, Self::Err>;
    fn insert(
        &mut self,
        object: &mut Self::Obj,
        key: Self::Key,
        value: Self::Out,
    ) -> Result<(), Self::Err>;
    fn end_object(&mut self, object: Self::Obj) -> Result<Self::Out, Self::Err>;
}

/// Failure reported by [`parse_with`].
#[derive(Debug)]
pub enum ParseError<E> {
    /// Grammar error: CPython message and *byte* offset into the input.
    Syntax { msg: &'static str, at: usize },
    /// Nesting deeper than the configured limit (`object` is false for arrays).
    Depth { object: bool },
    /// The builder failed.
    Build(E),
}

impl<E> From<E> for ParseError<E> {
    fn from(err: E) -> Self {
        Self::Build(err)
    }
}

/// Character offset (code points, as Python counts) of byte offset `at`.
#[must_use]
pub fn char_offset(bytes: &[u8], at: usize) -> usize {
    bytes[..at.min(bytes.len())]
        .iter()
        .filter(|b| (**b & 0xC0) != 0x80)
        .count()
}

/// Input text for [`parse_with`].
#[derive(Debug, Clone, Copy)]
pub struct Input<'a> {
    bytes: &'a [u8],
    /// Set when the input is valid UTF-8 (string runs are then borrowed as-is).
    text: Option<&'a str>,
}

impl<'a> Input<'a> {
    #[must_use]
    pub fn str(text: &'a str) -> Self {
        Self {
            bytes: text.as_bytes(),
            text: Some(text),
        }
    }

    /// Generalized UTF-8 that may contain encoded surrogates.
    #[must_use]
    pub fn wtf8(bytes: &'a [u8]) -> Self {
        match std::str::from_utf8(bytes) {
            Ok(text) => Self::str(text),
            Err(_) => Self { bytes, text: None },
        }
    }

    #[must_use]
    pub fn bytes(&self) -> &'a [u8] {
        self.bytes
    }
}

enum Frame<B: Builder> {
    Array(B::Arr),
    Object(B::Obj, Option<B::Key>),
}

struct Scanner<'a, 'b, B: Builder> {
    input: Input<'a>,
    builder: &'b mut B,
    max_depth: usize,
    scratch: Vec<u8>,
}

type PResult<T, E> = Result<T, ParseError<E>>;

fn is_ws(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r')
}

fn hex4(bytes: &[u8]) -> Option<u32> {
    let mut v = 0u32;
    for &b in bytes {
        let d = match b {
            b'0'..=b'9' => b - b'0',
            b'a'..=b'f' => b - b'a' + 10,
            b'A'..=b'F' => b - b'A' + 10,
            _ => return None,
        };
        v = (v << 4) | u32::from(d);
    }
    Some(v)
}

/// Append code point `cp` (surrogates allowed) as generalized UTF-8.
pub fn push_code_point(out: &mut Vec<u8>, cp: u32) {
    if cp < 0x80 {
        out.push(cp as u8);
    } else if cp < 0x800 {
        out.extend_from_slice(&[0xC0 | (cp >> 6) as u8, 0x80 | (cp & 0x3F) as u8]);
    } else if cp < 0x10000 {
        out.extend_from_slice(&[
            0xE0 | (cp >> 12) as u8,
            0x80 | ((cp >> 6) & 0x3F) as u8,
            0x80 | (cp & 0x3F) as u8,
        ]);
    } else {
        out.extend_from_slice(&[
            0xF0 | (cp >> 18) as u8,
            0x80 | ((cp >> 12) & 0x3F) as u8,
            0x80 | ((cp >> 6) & 0x3F) as u8,
            0x80 | (cp & 0x3F) as u8,
        ]);
    }
}

/// Decode one code point from generalized UTF-8 at `i`; returns `(cp, len)`.
#[must_use]
pub fn decode_code_point(bytes: &[u8], i: usize) -> (u32, usize) {
    let b0 = u32::from(bytes[i]);
    let cont = |k: usize| u32::from(bytes.get(i + k).copied().unwrap_or(0x80) & 0x3F);
    if b0 < 0x80 {
        (b0, 1)
    } else if b0 < 0xE0 {
        (((b0 & 0x1F) << 6) | cont(1), 2)
    } else if b0 < 0xF0 {
        (((b0 & 0x0F) << 12) | (cont(1) << 6) | cont(2), 3)
    } else {
        (
            ((b0 & 0x07) << 18) | (cont(1) << 12) | (cont(2) << 6) | cont(3),
            4,
        )
    }
}

impl<B: Builder> Scanner<'_, '_, B> {
    fn skip_ws(&self, mut i: usize) -> usize {
        while i < self.input.bytes.len() && is_ws(self.input.bytes[i]) {
            i += 1;
        }
        i
    }

    fn syntax<T>(msg: &'static str, at: usize) -> PResult<T, B::Err> {
        Err(ParseError::Syntax { msg, at })
    }

    /// `scanstring_unicode`: `start` is just past the opening quote.
    /// Returns the decoded string kind and the index just past the closing quote.
    fn scan_string(&mut self, start: usize) -> PResult<(StrKind, usize), B::Err> {
        let bytes = self.input.bytes;
        let len = bytes.len();
        let begin = start - 1;
        let mut escaped = false;
        let mut surrogate = false;
        let mut end = start;
        loop {
            let mut next = end;
            while next < len {
                let c = bytes[next];
                if c == b'"' || c == b'\\' {
                    break;
                }
                if c <= 0x1F {
                    return Self::syntax("Invalid control character at", next);
                }
                next += 1;
            }
            if next >= len {
                return Self::syntax("Unterminated string starting at", begin);
            }
            if escaped || bytes[next] == b'\\' {
                if !escaped {
                    self.scratch.clear();
                    escaped = true;
                }
                self.scratch.extend_from_slice(&bytes[end..next]);
            }
            if bytes[next] == b'"' {
                let kind = if escaped {
                    StrKind::Scratch { surrogate }
                } else {
                    StrKind::Slice(start, next)
                };
                return Ok((kind, next + 1));
            }
            // Backslash escape.
            next += 1;
            if next == len {
                return Self::syntax("Unterminated string starting at", begin);
            }
            let c = bytes[next];
            if c != b'u' {
                end = next + 1;
                let decoded = match c {
                    b'"' => b'"',
                    b'\\' => b'\\',
                    b'/' => b'/',
                    b'b' => 0x08,
                    b'f' => 0x0C,
                    b'n' => b'\n',
                    b'r' => b'\r',
                    b't' => b'\t',
                    _ => return Self::syntax("Invalid \\escape", end - 2),
                };
                self.scratch.push(decoded);
                continue;
            }
            next += 1;
            end = next + 4;
            if end >= len {
                return Self::syntax("Invalid \\uXXXX escape", next - 1);
            }
            let Some(mut cp) = hex4(&bytes[next..end]) else {
                return Self::syntax("Invalid \\uXXXX escape", end - 5);
            };
            if (0xD800..=0xDBFF).contains(&cp)
                && end + 6 < len
                && bytes[end] == b'\\'
                && bytes[end + 1] == b'u'
            {
                let Some(low) = hex4(&bytes[end + 2..end + 6]) else {
                    return Self::syntax("Invalid \\uXXXX escape", end + 1);
                };
                if (0xDC00..=0xDFFF).contains(&low) {
                    cp = 0x10000 + (((cp - 0xD800) << 10) | (low - 0xDC00));
                    end += 6;
                }
            }
            if (0xD800..=0xDFFF).contains(&cp) {
                surrogate = true;
            }
            push_code_point(&mut self.scratch, cp);
        }
    }

    /// `_match_number_unicode`; `None` means "not a number" (Expecting value).
    fn number(&mut self, start: usize) -> PResult<Option<(B::Out, usize)>, B::Err> {
        let bytes = self.input.bytes;
        let len = bytes.len();
        let digit = |i: usize| i < len && bytes[i].is_ascii_digit();
        let mut idx = start;
        if bytes[idx] == b'-' {
            idx += 1;
            if idx >= len {
                return Ok(None);
            }
        }
        match bytes[idx] {
            b'1'..=b'9' => {
                idx += 1;
                while digit(idx) {
                    idx += 1;
                }
            }
            b'0' => idx += 1,
            _ => return Ok(None),
        }
        let mut is_float = false;
        if idx + 1 < len && bytes[idx] == b'.' && bytes[idx + 1].is_ascii_digit() {
            is_float = true;
            idx += 2;
            while digit(idx) {
                idx += 1;
            }
        }
        if idx + 1 < len && (bytes[idx] == b'e' || bytes[idx] == b'E') {
            let e_start = idx;
            idx += 1;
            if idx + 1 < len && (bytes[idx] == b'-' || bytes[idx] == b'+') {
                idx += 1;
            }
            while digit(idx) {
                idx += 1;
            }
            if bytes[idx - 1].is_ascii_digit() {
                is_float = true;
            } else {
                idx = e_start;
            }
        }
        let Ok(text) = std::str::from_utf8(&bytes[start..idx]) else {
            return Ok(None);
        };
        let out = if is_float {
            let Ok(value) = text.parse::<f64>() else {
                return Ok(None);
            };
            self.builder.float(value)?
        } else {
            self.builder.int(text)?
        };
        Ok(Some((out, idx)))
    }

    fn read_key(&mut self, idx: usize) -> PResult<(B::Key, usize), B::Err> {
        let bytes = self.input.bytes;
        if idx >= bytes.len() || bytes[idx] != b'"' {
            return Self::syntax("Expecting property name enclosed in double quotes", idx);
        }
        let (kind, idx) = self.scan_string(idx + 1)?;
        let key = self.key_from(kind)?;
        let idx = self.skip_ws(idx);
        if idx >= bytes.len() || bytes[idx] != b':' {
            return Self::syntax("Expecting ':' delimiter", idx);
        }
        Ok((key, self.skip_ws(idx + 1)))
    }

    fn key_from(&mut self, kind: StrKind) -> PResult<B::Key, B::Err> {
        let text = self.input.text;
        let bytes = self.input.bytes;
        let value = match kind {
            StrKind::Slice(a, b) => match text {
                Some(t) => StrRef::Utf8(&t[a..b]),
                None => wtf8_ref(&bytes[a..b]),
            },
            StrKind::Scratch { surrogate } => {
                scratch_ref(&self.scratch, surrogate || text.is_none())
            }
        };
        Ok(self.builder.key(value)?)
    }

    fn string_from(&mut self, kind: StrKind) -> PResult<B::Out, B::Err> {
        let text = self.input.text;
        let bytes = self.input.bytes;
        let value = match kind {
            StrKind::Slice(a, b) => match text {
                Some(t) => StrRef::Utf8(&t[a..b]),
                None => wtf8_ref(&bytes[a..b]),
            },
            StrKind::Scratch { surrogate } => {
                scratch_ref(&self.scratch, surrogate || text.is_none())
            }
        };
        Ok(self.builder.string(value)?)
    }

    fn check_depth(&self, depth: usize, object: bool) -> PResult<(), B::Err> {
        if depth >= self.max_depth {
            return Err(ParseError::Depth { object });
        }
        Ok(())
    }

    /// `scan_once_unicode` for a whole document value starting at `idx`.
    fn value(&mut self, mut idx: usize) -> PResult<(B::Out, usize), B::Err> {
        let bytes = self.input.bytes;
        let len = bytes.len();
        let mut stack: Vec<Frame<B>> = Vec::new();
        'value: loop {
            if idx >= len {
                return Self::syntax("Expecting value", idx);
            }
            let rest = &bytes[idx..];
            let (mut value, mut end) = match bytes[idx] {
                b'"' => {
                    let (kind, end) = self.scan_string(idx + 1)?;
                    (self.string_from(kind)?, end)
                }
                b'{' => {
                    self.check_depth(stack.len(), true)?;
                    let obj = self.builder.object()?;
                    let i = self.skip_ws(idx + 1);
                    if i < len && bytes[i] == b'}' {
                        (self.builder.end_object(obj)?, i + 1)
                    } else {
                        let (key, i) = self.read_key(i)?;
                        stack.push(Frame::Object(obj, Some(key)));
                        idx = i;
                        continue 'value;
                    }
                }
                b'[' => {
                    self.check_depth(stack.len(), false)?;
                    let arr = self.builder.array()?;
                    let i = self.skip_ws(idx + 1);
                    if i < len && bytes[i] == b']' {
                        (self.builder.end_array(arr)?, i + 1)
                    } else {
                        stack.push(Frame::Array(arr));
                        idx = i;
                        continue 'value;
                    }
                }
                b'n' if rest.starts_with(b"null") => (self.builder.null()?, idx + 4),
                b't' if rest.starts_with(b"true") => (self.builder.boolean(true)?, idx + 4),
                b'f' if rest.starts_with(b"false") => (self.builder.boolean(false)?, idx + 5),
                b'N' if rest.starts_with(b"NaN") => (self.builder.float(f64::NAN)?, idx + 3),
                b'I' if rest.starts_with(b"Infinity") => {
                    (self.builder.float(f64::INFINITY)?, idx + 8)
                }
                b'-' if rest.starts_with(b"-Infinity") => {
                    (self.builder.float(f64::NEG_INFINITY)?, idx + 9)
                }
                _ => match self.number(idx)? {
                    Some(found) => found,
                    None => return Self::syntax("Expecting value", idx),
                },
            };
            // Attach the finished value to its parent container(s).
            loop {
                let Some(frame) = stack.last_mut() else {
                    return Ok((value, end));
                };
                let i = match frame {
                    Frame::Array(arr) => {
                        self.builder.push(arr, value)?;
                        self.skip_ws(end)
                    }
                    Frame::Object(obj, key) => {
                        let Some(k) = key.take() else {
                            return Self::syntax("Expecting value", end);
                        };
                        self.builder.insert(obj, k, value)?;
                        self.skip_ws(end)
                    }
                };
                let is_array = matches!(frame, Frame::Array(_));
                let close = if is_array { b']' } else { b'}' };
                if i < len && bytes[i] == close {
                    value = match stack.pop() {
                        Some(Frame::Array(arr)) => self.builder.end_array(arr)?,
                        Some(Frame::Object(obj, _)) => self.builder.end_object(obj)?,
                        None => return Self::syntax("Expecting value", i),
                    };
                    end = i + 1;
                    continue;
                }
                if i >= len || bytes[i] != b',' {
                    return Self::syntax("Expecting ',' delimiter", i);
                }
                let i = self.skip_ws(i + 1);
                if is_array {
                    idx = i;
                } else {
                    let (key, i) = self.read_key(i)?;
                    if let Some(Frame::Object(_, slot)) = stack.last_mut() {
                        *slot = Some(key);
                    }
                    idx = i;
                }
                continue 'value;
            }
        }
    }
}

#[derive(Clone, Copy)]
enum StrKind {
    Slice(usize, usize),
    Scratch { surrogate: bool },
}

fn wtf8_ref(bytes: &[u8]) -> StrRef<'_> {
    match std::str::from_utf8(bytes) {
        Ok(s) => StrRef::Utf8(s),
        Err(_) => StrRef::Wtf8(bytes),
    }
}

fn scratch_ref(scratch: &[u8], maybe_wtf8: bool) -> StrRef<'_> {
    if maybe_wtf8 {
        wtf8_ref(scratch)
    } else {
        match std::str::from_utf8(scratch) {
            Ok(s) => StrRef::Utf8(s),
            Err(_) => StrRef::Wtf8(scratch),
        }
    }
}

/// Parse a whole JSON document (`json.loads` semantics, without the BOM check).
///
/// `max_depth` is the number of nested containers accepted.
pub fn parse_with<B: Builder>(
    input: Input<'_>,
    max_depth: usize,
    builder: &mut B,
) -> Result<B::Out, ParseError<B::Err>> {
    let mut scanner = Scanner {
        input,
        builder,
        max_depth,
        scratch: Vec::new(),
    };
    let start = scanner.skip_ws(0);
    let (value, end) = scanner.value(start)?;
    let end = scanner.skip_ws(end);
    if end != input.bytes.len() {
        return Err(ParseError::Syntax {
            msg: "Extra data",
            at: end,
        });
    }
    Ok(value)
}

struct ValueBuilder;

impl Builder for ValueBuilder {
    type Out = Value;
    type Arr = Vec<Value>;
    type Obj = Map;
    type Key = Arc<str>;
    type Err = &'static str;

    fn null(&mut self) -> Result<Value, Self::Err> {
        Ok(Value::Null)
    }
    fn boolean(&mut self, value: bool) -> Result<Value, Self::Err> {
        Ok(Value::Bool(value))
    }
    fn int(&mut self, text: &str) -> Result<Value, Self::Err> {
        Ok(int_from_digits(text))
    }
    fn float(&mut self, value: f64) -> Result<Value, Self::Err> {
        Ok(Value::Float(value))
    }
    fn string(&mut self, value: StrRef<'_>) -> Result<Value, Self::Err> {
        match value {
            StrRef::Utf8(s) => Ok(Value::str(s)),
            StrRef::Wtf8(_) => Err("Lone surrogate escape is not representable"),
        }
    }
    fn key(&mut self, value: StrRef<'_>) -> Result<Arc<str>, Self::Err> {
        match value {
            StrRef::Utf8(s) => Ok(Arc::from(s)),
            StrRef::Wtf8(_) => Err("Lone surrogate escape is not representable"),
        }
    }
    fn array(&mut self) -> Result<Vec<Value>, Self::Err> {
        Ok(Vec::new())
    }
    fn push(&mut self, array: &mut Vec<Value>, value: Value) -> Result<(), Self::Err> {
        array.push(value);
        Ok(())
    }
    fn end_array(&mut self, array: Vec<Value>) -> Result<Value, Self::Err> {
        Ok(Value::array(array))
    }
    fn object(&mut self) -> Result<Map, Self::Err> {
        Ok(new_map())
    }
    fn insert(&mut self, object: &mut Map, key: Arc<str>, value: Value) -> Result<(), Self::Err> {
        object.insert(key, value);
        Ok(())
    }
    fn end_object(&mut self, object: Map) -> Result<Value, Self::Err> {
        Ok(Value::object(object))
    }
}

/// Convert canonical integer digits (optional `-`) into `Int` or `BigInt`.
fn int_from_digits(text: &str) -> Value {
    match text.parse::<i64>() {
        Ok(i) => Value::Int(i),
        Err(_) => Value::BigInt(Arc::from(text)),
    }
}

fn json_error(src: &[u8], msg: &str, at: usize) -> JsonError {
    let prefix = &src[..at.min(src.len())];
    let pos = char_offset(src, at);
    let line = prefix.iter().filter(|b| **b == b'\n').count() + 1;
    let column = match prefix.iter().rposition(|b| *b == b'\n') {
        Some(i) => char_offset(&prefix[i + 1..], prefix.len() - i - 1) + 1,
        None => pos + 1,
    };
    JsonError {
        msg: msg.to_owned(),
        pos,
        line,
        column,
    }
}

/// Parse JSON text into a [`Value`] (Python `json.loads` semantics).
///
/// Lone surrogate escapes are rejected because [`Value::Str`] holds UTF-8.
pub fn parse(src: &str) -> Result<Value, JsonError> {
    let input = Input::str(src);
    parse_with(input, MAX_DEPTH, &mut ValueBuilder).map_err(|err| match err {
        ParseError::Syntax { msg, at } => json_error(src.as_bytes(), msg, at),
        ParseError::Depth { object } => json_error(
            src.as_bytes(),
            if object {
                "maximum recursion depth exceeded while decoding a JSON object"
            } else {
                "maximum recursion depth exceeded while decoding a JSON array"
            },
            0,
        ),
        ParseError::Build(msg) => json_error(src.as_bytes(), msg, 0),
    })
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

// ---------------------------------------------------------------------------
// Encoding
// ---------------------------------------------------------------------------

const ESC_NONE: u8 = 0;
const ESC_UNICODE: u8 = b'u';

/// Escape class of an ASCII byte: `0` raw, `b'u'` → `\u00XX`, otherwise the short escape letter.
const fn ascii_escape_table() -> [u8; 128] {
    let mut table = [ESC_NONE; 128];
    let mut i = 0;
    while i < 0x20 {
        table[i] = ESC_UNICODE;
        i += 1;
    }
    table[0x08] = b'b';
    table[0x09] = b't';
    table[0x0A] = b'n';
    table[0x0C] = b'f';
    table[0x0D] = b'r';
    table[b'"' as usize] = b'"';
    table[b'\\' as usize] = b'\\';
    table
}

static ASCII_ESCAPES: [u8; 128] = ascii_escape_table();

const HEX: &[u8; 16] = b"0123456789abcdef";

fn push_u_escape(out: &mut Vec<u8>, unit: u32) {
    out.extend_from_slice(&[
        b'\\',
        b'u',
        HEX[((unit >> 12) & 0xF) as usize],
        HEX[((unit >> 8) & 0xF) as usize],
        HEX[((unit >> 4) & 0xF) as usize],
        HEX[(unit & 0xF) as usize],
    ]);
}

/// Append the JSON string literal for generalized UTF-8 `s`, exactly as
/// CPython's `encode_basestring_ascii` (`ensure_ascii=True`) or
/// `encode_basestring` (`ensure_ascii=False`) would.
///
/// With `ensure_ascii=False`, surrogate code points are copied through as
/// generalized UTF-8 (the caller decides how to surface them).
pub fn escape_into(out: &mut Vec<u8>, s: &[u8], ensure_ascii: bool) {
    out.reserve(s.len() + 2);
    out.push(b'"');
    let mut run = 0;
    let mut i = 0;
    while i < s.len() {
        let b = s[i];
        if b < 0x80 {
            let class = ASCII_ESCAPES[b as usize];
            let del = ensure_ascii && b == 0x7F;
            if class == ESC_NONE && !del {
                i += 1;
                continue;
            }
            out.extend_from_slice(&s[run..i]);
            if class == ESC_UNICODE || del {
                push_u_escape(out, u32::from(b));
            } else {
                out.extend_from_slice(&[b'\\', class]);
            }
            i += 1;
            run = i;
        } else if ensure_ascii {
            out.extend_from_slice(&s[run..i]);
            let (cp, n) = decode_code_point(s, i);
            if cp >= 0x10000 {
                let v = cp - 0x10000;
                push_u_escape(out, 0xD800 | (v >> 10));
                push_u_escape(out, 0xDC00 | (v & 0x3FF));
            } else {
                push_u_escape(out, cp);
            }
            i += n;
            run = i;
        } else {
            i += 1;
        }
    }
    out.extend_from_slice(&s[run..]);
    out.push(b'"');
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
    fn encode_opaque(&mut self, opaque: &Opaque, out: &mut Vec<u8>) -> Result<(), String>;
}

/// Encoder that rejects opaque values (`TypeError: Object of type X is not JSON serializable`).
pub struct RejectOpaque;

impl OpaqueEncoder for RejectOpaque {
    fn encode_opaque(&mut self, opaque: &Opaque, _out: &mut Vec<u8>) -> Result<(), String> {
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
    let mut out = Vec::new();
    write_value(&mut out, value, opts, encoder, 0)?;
    String::from_utf8(out).map_err(|e| DumpError(e.to_string()))
}

fn write_value(
    out: &mut Vec<u8>,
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
        Value::Null => out.extend_from_slice(b"null"),
        Value::Bool(true) => out.extend_from_slice(b"true"),
        Value::Bool(false) => out.extend_from_slice(b"false"),
        Value::Int(i) => {
            let mut s = String::new();
            let _ = write!(s, "{i}");
            out.extend_from_slice(s.as_bytes());
        }
        Value::BigInt(s) => out.extend_from_slice(s.as_bytes()),
        Value::Float(f) => {
            if !f.is_finite() && !opts.allow_nan {
                return Err(DumpError(format!(
                    "Out of range float values are not JSON compliant: {}",
                    pyfloat::repr(*f)
                )));
            }
            out.extend_from_slice(pyfloat::json_float(*f).as_bytes());
        }
        Value::Str(s) => escape_into(out, s.as_bytes(), opts.ensure_ascii),
        Value::Array(items) => {
            if items.is_empty() {
                out.extend_from_slice(b"[]");
                return Ok(());
            }
            out.push(b'[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    separator(out, opts, level + 1);
                } else if let Some(n) = opts.indent {
                    newline_indent(out, n, level + 1);
                }
                write_value(out, item, opts, enc, level + 1)?;
            }
            if let Some(n) = opts.indent {
                newline_indent(out, n, level);
            }
            out.push(b']');
        }
        Value::Object(map) => {
            if map.is_empty() {
                out.extend_from_slice(b"{}");
                return Ok(());
            }
            out.push(b'{');
            let mut entries: Vec<(&Arc<str>, &Value)> = map.iter().collect();
            if opts.sort_keys {
                entries.sort_by(|a, b| a.0.cmp(b.0));
            }
            for (i, (k, v)) in entries.into_iter().enumerate() {
                if i > 0 {
                    separator(out, opts, level + 1);
                } else if let Some(n) = opts.indent {
                    newline_indent(out, n, level + 1);
                }
                escape_into(out, k.as_bytes(), opts.ensure_ascii);
                out.extend_from_slice(opts.key_separator.as_bytes());
                write_value(out, v, opts, enc, level + 1)?;
            }
            if let Some(n) = opts.indent {
                newline_indent(out, n, level);
            }
            out.push(b'}');
        }
        Value::Opaque(o) => enc.encode_opaque(o, out).map_err(DumpError)?,
    }
    Ok(())
}

fn separator(out: &mut Vec<u8>, opts: &DumpOptions, level: usize) {
    match opts.indent {
        Some(n) => {
            // Python drops the trailing space of ", " when indenting.
            out.extend_from_slice(opts.item_separator.trim_end().as_bytes());
            newline_indent(out, n, level);
        }
        None => out.extend_from_slice(opts.item_separator.as_bytes()),
    }
}

fn newline_indent(out: &mut Vec<u8>, indent: usize, level: usize) {
    out.push(b'\n');
    out.resize(out.len() + indent * level, b' ');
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

    fn err_of(src: &str) -> (String, usize) {
        let e = parse(src).unwrap_err();
        (e.msg, e.pos)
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
        assert_eq!(parse("-0.0").unwrap(), Value::Float(-0.0));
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
    fn error_messages_and_positions_match_cpython() {
        let cases: &[(&str, &str, usize)] = &[
            ("", "Expecting value", 0),
            (" ", "Expecting value", 1),
            ("[1,]", "Expecting value", 3),
            (
                "{\"a\":1,}",
                "Expecting property name enclosed in double quotes",
                7,
            ),
            ("\"\\x\"", "Invalid \\escape", 1),
            ("\"\\u12\"", "Invalid \\uXXXX escape", 2),
            ("\"\\u12zz\"", "Invalid \\uXXXX escape", 2),
            ("\"abc", "Unterminated string starting at", 0),
            ("\"a\tb\"", "Invalid control character at", 2),
            ("[1 2]", "Expecting ',' delimiter", 3),
            ("{\"a\" 1}", "Expecting ':' delimiter", 5),
            ("{\"a\":1 \"b\":2}", "Expecting ',' delimiter", 7),
            (
                "{1:2}",
                "Expecting property name enclosed in double quotes",
                1,
            ),
            ("-", "Expecting value", 0),
            ("01", "Extra data", 1),
            ("1e+", "Extra data", 1),
            ("[", "Expecting value", 1),
            ("{", "Expecting property name enclosed in double quotes", 1),
            ("{\"a\"", "Expecting ':' delimiter", 4),
            ("NaNx", "Extra data", 3),
            ("\"\\", "Unterminated string starting at", 0),
            ("\"\\u", "Invalid \\uXXXX escape", 2),
            ("\"\\ud800\\", "Unterminated string starting at", 0),
            ("\"\\ud800\\u", "Invalid \\uXXXX escape", 8),
            ("\"\\ud800\\udc0", "Invalid \\uXXXX escape", 8),
            ("\"\\ud800\\uzzzz\"", "Invalid \\uXXXX escape", 8),
            ("[\"\u{e9}\", x]", "Expecting value", 6),
        ];
        for (src, msg, pos) in cases {
            assert_eq!(err_of(src), ((*msg).to_owned(), *pos), "{src:?}");
        }
    }

    #[test]
    fn accepts_exponent_edge_cases_like_python() {
        assert!(parse("1e").is_err());
        assert_eq!(parse("1E2").unwrap(), Value::Float(100.0));
        assert_eq!(parse("1.5E+3").unwrap(), Value::Float(1500.0));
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
    fn surrogate_pairs_decode_and_lone_surrogates_are_reported() {
        assert_eq!(parse(r#""\ud83d\ude00""#).unwrap(), Value::str("😀"));
        assert!(parse(r#""\ud83d""#).is_err());
    }

    struct Raw;
    impl Builder for Raw {
        type Out = Vec<u8>;
        type Arr = Vec<u8>;
        type Obj = Vec<u8>;
        type Key = Vec<u8>;
        type Err = ();
        fn null(&mut self) -> Result<Vec<u8>, ()> {
            Ok(b"null".to_vec())
        }
        fn boolean(&mut self, v: bool) -> Result<Vec<u8>, ()> {
            Ok(if v {
                b"true".to_vec()
            } else {
                b"false".to_vec()
            })
        }
        fn int(&mut self, t: &str) -> Result<Vec<u8>, ()> {
            Ok(t.as_bytes().to_vec())
        }
        fn float(&mut self, v: f64) -> Result<Vec<u8>, ()> {
            Ok(pyfloat::json_float(v).into_bytes())
        }
        fn string(&mut self, s: StrRef<'_>) -> Result<Vec<u8>, ()> {
            Ok(match s {
                StrRef::Utf8(t) => t.as_bytes().to_vec(),
                StrRef::Wtf8(b) => b.to_vec(),
            })
        }
        fn key(&mut self, s: StrRef<'_>) -> Result<Vec<u8>, ()> {
            self.string(s)
        }
        fn array(&mut self) -> Result<Vec<u8>, ()> {
            Ok(b"[".to_vec())
        }
        fn push(&mut self, a: &mut Vec<u8>, v: Vec<u8>) -> Result<(), ()> {
            if a.len() > 1 {
                a.push(b',');
            }
            a.extend(v);
            Ok(())
        }
        fn end_array(&mut self, mut a: Vec<u8>) -> Result<Vec<u8>, ()> {
            a.push(b']');
            Ok(a)
        }
        fn object(&mut self) -> Result<Vec<u8>, ()> {
            Ok(b"{".to_vec())
        }
        fn insert(&mut self, o: &mut Vec<u8>, k: Vec<u8>, v: Vec<u8>) -> Result<(), ()> {
            if o.len() > 1 {
                o.push(b',');
            }
            o.extend(k);
            o.push(b':');
            o.extend(v);
            Ok(())
        }
        fn end_object(&mut self, mut o: Vec<u8>) -> Result<Vec<u8>, ()> {
            o.push(b'}');
            Ok(o)
        }
    }

    #[test]
    fn lone_surrogates_follow_cpython_pairing_rules() {
        let raw = |src: &str| parse_with(Input::str(src), 10, &mut Raw).unwrap();
        assert_eq!(raw(r#""\ud800""#), b"\xED\xA0\x80".to_vec());
        assert_eq!(raw(r#""\ud800\u0041""#), b"\xED\xA0\x80A".to_vec());
        assert_eq!(
            raw(r#""\udc00\ud800""#),
            b"\xED\xB0\x80\xED\xA0\x80".to_vec()
        );
        assert_eq!(raw(r#""\ud83d\ude00""#), "😀".as_bytes().to_vec());
        // Raw surrogates in generalized UTF-8 input pass through unchanged.
        let wtf = b"[\"a\xED\xA0\x80\",{\"\xED\xB0\x80\":1}]";
        assert_eq!(
            parse_with(Input::wtf8(wtf), 10, &mut Raw).unwrap(),
            b"[a\xED\xA0\x80,{\xED\xB0\x80:1}]".to_vec()
        );
    }

    #[test]
    fn depth_limit_is_enforced_per_container() {
        let ok = format!("{}{}", "[".repeat(10), "]".repeat(10));
        assert!(parse_with(Input::str(&ok), 10, &mut Raw).is_ok());
        let deep = format!("{}{}", "[".repeat(11), "]".repeat(11));
        assert!(matches!(
            parse_with(Input::str(&deep), 10, &mut Raw),
            Err(ParseError::Depth { object: false })
        ));
        let deep_obj = format!("{}1{}", "{\"a\":".repeat(11), "}".repeat(11));
        assert!(matches!(
            parse_with(Input::str(&deep_obj), 10, &mut Raw),
            Err(ParseError::Depth { object: true })
        ));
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
    fn escaping_matches_cpython_tables() {
        let mut out = Vec::new();
        escape_into(
            &mut out,
            "\u{7f}\u{0}\u{8}\u{c}\u{1f}\"\\/\u{2028}".as_bytes(),
            true,
        );
        assert_eq!(out, br#""\u007f\u0000\b\f\u001f\"\\/\u2028""#.to_vec());
        out.clear();
        escape_into(&mut out, "\u{7f}\u{0}\u{2028}é".as_bytes(), false);
        assert_eq!(out, "\"\u{7f}\\u0000\u{2028}é\"".as_bytes().to_vec());
        out.clear();
        escape_into(&mut out, b"\xED\xA0\x80", true);
        assert_eq!(out, br#""\ud800""#.to_vec());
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
