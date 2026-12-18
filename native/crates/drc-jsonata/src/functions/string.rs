//! String functions.

use super::{arg, casefold, py_int_i64, reject_null, upper};
use crate::error::{JErr, JResult};
use crate::eval::Ev;
use crate::stringify::string_of;
use crate::value::JV;

fn chars(s: &str) -> Vec<char> {
    s.chars().collect()
}

fn s_of(v: &JV) -> Option<&str> {
    v.as_str()
}

/// Python `str` argument where the reference implementation calls string methods.
fn need_str<'a>(v: &'a JV, method: &str) -> JResult<&'a str> {
    match v {
        JV::Str(s) => Ok(s),
        other => Err(JErr::py(
            "AttributeError",
            format!(
                "'{}' object has no attribute '{method}'",
                other.py_type_name()
            ),
        )),
    }
}

pub(super) fn string(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let prettify = arg(args, 1).py_truthy();
    Ok(match string_of(arg(args, 0), prettify)? {
        Some(s) => JV::string(s),
        None => JV::Undef,
    })
}

/// `Functions.substr` on code points.
pub(crate) fn substr(s: &[char], start: i64, length: i64) -> String {
    let len = s.len() as i64;
    if start >= len {
        return String::new();
    }
    let mut start = if start >= 0 {
        start
    } else if len + start < 0 {
        0
    } else {
        len + start
    };
    if start < 0 {
        start = 0;
    }
    let length = if length < 0 {
        return String::new();
    } else if length > len {
        len
    } else {
        length
    };
    if start >= len {
        return String::new();
    }
    let end = (start + length).min(len);
    s[start as usize..end as usize].iter().collect()
}

pub(super) fn substring(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (string, start, length) = (arg(args, 0), arg(args, 1), arg(args, 2));
    reject_null(&[string, start, length])?;
    if string.is_undef() {
        return Ok(JV::Undef);
    }
    if start.is_undef() {
        return Ok(if length.is_undef() {
            string.clone()
        } else {
            JV::str("")
        });
    }
    let mut start = py_int_i64(start)?;
    let length = if length.is_undef() {
        None
    } else {
        Some(py_int_i64(length)?)
    };
    let s = chars(need_str(string, "__len__")?);
    let str_length = s.len() as i64;
    if str_length.saturating_add(start) < 0 {
        start = 0;
    }
    if let Some(l) = length {
        if l <= 0 {
            return Ok(JV::str(""));
        }
        return Ok(JV::string(substr(&s, start, l)));
    }
    Ok(JV::string(substr(&s, start, str_length)))
}

pub(super) fn substring_before(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (string, chars_) = (arg(args, 0), arg(args, 1));
    reject_null(&[string, chars_])?;
    let Some(s) = s_of(string) else {
        return Ok(JV::Undef);
    };
    let Some(c) = s_of(chars_) else {
        return Ok(string.clone());
    };
    Ok(match s.find(c) {
        Some(pos) => JV::str(&s[..pos]),
        None => string.clone(),
    })
}

pub(super) fn substring_after(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (string, chars_) = (arg(args, 0), arg(args, 1));
    reject_null(&[string, chars_])?;
    let Some(s) = s_of(string) else {
        return Ok(JV::Undef);
    };
    let Some(c) = s_of(chars_) else {
        return Ok(string.clone());
    };
    Ok(match s.find(c) {
        Some(pos) => JV::str(&s[pos + c.len()..]),
        None => string.clone(),
    })
}

fn unary_str(args: &[JV], f: impl FnOnce(&str) -> JV) -> JResult<JV> {
    let v = arg(args, 0);
    match v {
        JV::Undef => Ok(JV::Undef),
        JV::Null => Err(JErr::code("T0410", -1)),
        JV::Str(s) => Ok(f(s)),
        other => Err(JErr::py(
            "AttributeError",
            format!(
                "'{}' object has no attribute 'casefold'",
                other.py_type_name()
            ),
        )),
    }
}

pub(super) fn lowercase(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    unary_str(args, |s| JV::string(casefold(s)))
}

pub(super) fn uppercase(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    unary_str(args, |s| JV::string(upper(s)))
}

pub(super) fn length(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    unary_str(args, |s| JV::Int(s.chars().count() as i64))
}

pub(super) fn trim(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    unary_str(args, |s| {
        let mut out = String::with_capacity(s.len());
        let mut in_ws = false;
        for c in s.chars() {
            if matches!(c, ' ' | '\t' | '\n' | '\r') {
                if !in_ws {
                    out.push(' ');
                }
                in_ws = true;
            } else {
                out.push(c);
                in_ws = false;
            }
        }
        let mut r: &str = &out;
        if let Some(rest) = r.strip_prefix(' ') {
            r = rest;
        }
        if let Some(rest) = r.strip_suffix(' ') {
            r = rest;
        }
        JV::str(r)
    })
}

fn pad_with(s: &str, size: i64, pad_str: &str, left: bool) -> String {
    let sc = chars(s);
    let pad_str = if pad_str.is_empty() { " " } else { pad_str };
    let pads = size - sc.len() as i64;
    if pads <= 0 {
        return s.to_string();
    }
    let plen = pad_str.chars().count() as i64;
    let padding: Vec<char> = pad_str.repeat((pads / plen + 1) as usize).chars().collect();
    let p = substr(&padding, 0, pads);
    if left { p + s } else { format!("{s}{p}") }
}

pub(super) fn pad(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (string, width, ch) = (arg(args, 0), arg(args, 1), arg(args, 2));
    reject_null(&[string, width, ch])?;
    let JV::Str(s) = string else {
        return Ok(JV::Undef);
    };
    let ch = match ch {
        JV::Str(c) if !c.is_empty() => c.to_string(),
        _ => " ".to_string(),
    };
    if width.is_undef() {
        return Ok(string.clone());
    }
    let width = py_int_i64(width).unwrap_or(0);
    Ok(JV::string(if width < 0 {
        pad_with(s, width.saturating_neg(), &ch, true)
    } else {
        pad_with(s, width, &ch, false)
    }))
}

pub(super) fn join(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (strs, sep) = (arg(args, 0), arg(args, 1));
    if strs.is_undef() {
        return Ok(JV::Undef);
    }
    let sep = match sep {
        JV::Undef => "",
        JV::Str(s) => s,
        other => {
            return Err(JErr::py(
                "AttributeError",
                format!("'{}' object has no attribute 'join'", other.py_type_name()),
            ));
        }
    };
    let items: Vec<JV> = match strs {
        JV::Arr(a) => a.items.clone(),
        JV::Str(s) => s.chars().map(|c| JV::string(c.to_string())).collect(),
        other => {
            return Err(JErr::type_error(format!(
                "can only join an iterable, not '{}'",
                other.py_type_name()
            )));
        }
    };
    let mut parts = Vec::with_capacity(items.len());
    for (i, it) in items.iter().enumerate() {
        match it {
            JV::Str(s) => parts.push(s.to_string()),
            other => {
                return Err(JErr::type_error(format!(
                    "sequence item {i}: expected str instance, {} found",
                    other.py_type_name()
                )));
            }
        }
    }
    Ok(JV::string(parts.join(sep)))
}

const B64: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

pub(super) fn base64encode(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    unary_str(args, |s| {
        let b = s.as_bytes();
        let mut out = String::with_capacity(b.len().div_ceil(3) * 4);
        for chunk in b.chunks(3) {
            let n = (u32::from(chunk[0]) << 16)
                | (u32::from(*chunk.get(1).unwrap_or(&0)) << 8)
                | u32::from(*chunk.get(2).unwrap_or(&0));
            out.push(B64[(n >> 18) as usize & 63] as char);
            out.push(B64[(n >> 12) as usize & 63] as char);
            out.push(if chunk.len() > 1 {
                B64[(n >> 6) as usize & 63] as char
            } else {
                '='
            });
            out.push(if chunk.len() > 2 {
                B64[n as usize & 63] as char
            } else {
                '='
            });
        }
        JV::string(out)
    })
}

/// `binascii.a2b_base64(s, strict_mode=False)`; `None` on error.
fn a2b_base64(s: &[u8]) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(s.len() * 3 / 4);
    let mut quad_pos = 0;
    let mut leftchar: u32 = 0;
    let mut pads = 0;
    for &ch in s {
        if ch == b'=' {
            if quad_pos >= 2 {
                pads += 1;
                if quad_pos + pads >= 4 {
                    return Some(out);
                }
            }
            continue;
        }
        let Some(v) = B64.iter().position(|&c| c == ch) else {
            continue;
        };
        let v = v as u32;
        pads = 0;
        match quad_pos {
            0 => {
                quad_pos = 1;
                leftchar = v;
            }
            1 => {
                quad_pos = 2;
                out.push(((leftchar << 2) | (v >> 4)) as u8);
                leftchar = v & 0x0f;
            }
            2 => {
                quad_pos = 3;
                out.push(((leftchar << 4) | (v >> 2)) as u8);
                leftchar = v & 0x03;
            }
            _ => {
                quad_pos = 0;
                out.push(((leftchar << 6) | v) as u8);
                leftchar = 0;
            }
        }
    }
    if quad_pos != 0 { None } else { Some(out) }
}

pub(super) fn base64decode(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    unary_str(args, |s| {
        match a2b_base64(s.as_bytes()).and_then(|b| String::from_utf8(b).ok()) {
            Some(t) => JV::string(t),
            None => JV::Undef,
        }
    })
}

/// `urllib.parse.quote(s, safe)`.
fn quote(s: &str, safe: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for &b in s.as_bytes() {
        let c = b as char;
        if b.is_ascii_alphanumeric() || b"_.-~".contains(&b) || (b.is_ascii() && safe.contains(c)) {
            out.push(c);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

pub(super) fn encode_url_component(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    unary_str(args, |s| JV::string(quote(s, "~()*!.'")))
}

pub(super) fn encode_url(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    unary_str(args, |s| JV::string(quote(s, "~@#$&()*!+=:;,.?/'")))
}

fn hex(b: u8) -> Option<u8> {
    (b as char).to_digit(16).map(|d| d as u8)
}

fn decode_error(bytes: &[u8], err: std::str::Utf8Error) -> JErr {
    let pos = err.valid_up_to();
    let msg = match err.error_len() {
        None => {
            let end = bytes.len() - 1;
            if end > pos {
                format!(
                    "'utf-8' codec can't decode bytes in position {pos}-{end}: unexpected end of data"
                )
            } else {
                format!(
                    "'utf-8' codec can't decode byte 0x{:02x} in position {pos}: unexpected end of data",
                    bytes[pos]
                )
            }
        }
        Some(len) => {
            let b = bytes[pos];
            let reason = if (0x80..0xc2).contains(&b) || b >= 0xf5 {
                "invalid start byte"
            } else {
                "invalid continuation byte"
            };
            // CPython reports the maximal invalid subpart, like `error_len`.
            if len > 1 {
                let end = pos + len - 1;
                format!("'utf-8' codec can't decode bytes in position {pos}-{end}: {reason}")
            } else {
                format!("'utf-8' codec can't decode byte 0x{b:02x} in position {pos}: {reason}")
            }
        }
    };
    JErr::py("UnicodeDecodeError", msg)
}

/// `urllib.parse.unquote(s, errors="strict")`.
fn unquote(s: &str) -> JResult<String> {
    if !s.contains('%') {
        return Ok(s.to_string());
    }
    let mut out = String::with_capacity(s.len());
    let mut rest = s;
    while !rest.is_empty() {
        let ascii_len = rest.bytes().take_while(u8::is_ascii).count();
        if ascii_len == 0 {
            let n = rest.find(|c: char| c.is_ascii()).unwrap_or(rest.len());
            out.push_str(&rest[..n]);
            rest = &rest[n..];
            continue;
        }
        let chunk = &rest.as_bytes()[..ascii_len];
        let mut bytes = Vec::with_capacity(chunk.len());
        let mut i = 0;
        while i < chunk.len() {
            if chunk[i] == b'%' && i + 2 < chunk.len() {
                if let (Some(h), Some(l)) = (hex(chunk[i + 1]), hex(chunk[i + 2])) {
                    bytes.push(h * 16 + l);
                    i += 3;
                    continue;
                }
            }
            bytes.push(chunk[i]);
            i += 1;
        }
        match std::str::from_utf8(&bytes) {
            Ok(t) => out.push_str(t),
            Err(e) => return Err(decode_error(&bytes, e)),
        }
        rest = &rest[ascii_len..];
    }
    Ok(out)
}

pub(super) fn decode_url(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    match arg(args, 0) {
        JV::Undef => Ok(JV::Undef),
        JV::Null => Err(JErr::code("T0410", -1)),
        JV::Str(s) => Ok(JV::string(unquote(s)?)),
        other => Err(JErr::type_error(format!(
            "a bytes-like object is required, not '{}'",
            other.py_type_name()
        ))),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn base64_roundtrip_and_lenient_decoding() {
        assert_eq!(a2b_base64(b"aGVsbG8=").unwrap(), b"hello");
        assert_eq!(
            a2b_base64(b"aGV sbG8").unwrap_or_default(),
            Vec::<u8>::new()
        );
        assert!(a2b_base64(b"aGVsbG8").is_none());
    }

    #[test]
    fn url_coding() {
        assert_eq!(quote("a b/ü", "~()*!.'"), "a%20b%2F%C3%BC");
        assert_eq!(unquote("%E2%82%AC%zz").unwrap(), "€%zz");
        assert!(unquote("%ff").is_err());
        // Messages match CPython's UTF-8 decoder (maximal invalid subpart).
        let msg = |s: &str| unquote(s).unwrap_err().message.clone();
        assert_eq!(
            msg("%E0%A4%"),
            "'utf-8' codec can't decode bytes in position 0-1: invalid continuation byte"
        );
        assert_eq!(
            msg("%F0%90%80"),
            "'utf-8' codec can't decode bytes in position 0-2: unexpected end of data"
        );
        assert_eq!(
            msg("%E0%"),
            "'utf-8' codec can't decode byte 0xe0 in position 0: invalid continuation byte"
        );
        assert_eq!(
            msg("%ED%A0%80"),
            "'utf-8' codec can't decode byte 0xed in position 0: invalid continuation byte"
        );
    }
}
