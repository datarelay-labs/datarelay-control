//! Python `str` semantics needed by detection and masking.
//!
//! Python strings are sequences of code points and may contain lone
//! surrogates (for example from `json.loads('"\ud800"')`). Rust strings
//! cannot, so text that must keep Python semantics is handled as code points
//! (`u32`). Character classes follow the Unicode database shipped with the
//! control plane's CPython (Unicode 15.0.0 for Python 3.12).

use std::fmt::Write as _;

use drc_core::pystr;

/// First code point of every Unicode `Nd` (decimal digit) run of ten
/// characters in Unicode 15.0.0. Each run maps to the digit values 0..=9.
/// Python `re` `\d` on `str` patterns matches exactly these characters and
/// `int(ch)` yields `ch - zero`.
const ND_ZEROS: [u32; 68] = [
    0x30, 0x660, 0x6f0, 0x7c0, 0x966, 0x9e6, 0xa66, 0xae6, 0xb66, 0xbe6, 0xc66, 0xce6, 0xd66,
    0xde6, 0xe50, 0xed0, 0xf20, 0x1040, 0x1090, 0x17e0, 0x1810, 0x1946, 0x19d0, 0x1a80, 0x1a90,
    0x1b50, 0x1bb0, 0x1c40, 0x1c50, 0xa620, 0xa8d0, 0xa900, 0xa9d0, 0xa9f0, 0xaa50, 0xabf0, 0xff10,
    0x104a0, 0x10d30, 0x11066, 0x110f0, 0x11136, 0x111d0, 0x112f0, 0x11450, 0x114d0, 0x11650,
    0x116c0, 0x11730, 0x118e0, 0x11950, 0x11c50, 0x11d50, 0x11da0, 0x11f50, 0x16a60, 0x16ac0,
    0x16b50, 0x1d7ce, 0x1d7d8, 0x1d7e2, 0x1d7ec, 0x1d7f6, 0x1e140, 0x1e2f0, 0x1e4f0, 0x1e950,
    0x1fbf0,
];

/// Decimal value of a Unicode `Nd` code point (`None` for anything else).
#[must_use]
pub fn decimal_value(cp: u32) -> Option<u32> {
    let idx = ND_ZEROS.partition_point(|&zero| zero <= cp);
    if idx == 0 {
        return None;
    }
    let offset = cp - ND_ZEROS[idx - 1];
    (offset < 10).then_some(offset)
}

/// Python `re` `\d` for `str` patterns.
#[must_use]
pub fn is_decimal(cp: u32) -> bool {
    decimal_value(cp).is_some()
}

/// `str.isspace()` for one code point.
#[must_use]
pub fn is_space(cp: u32) -> bool {
    char::from_u32(cp).is_some_and(pystr::is_space)
}

/// True for UTF-16 surrogate code points (never valid in UTF-8).
#[must_use]
pub fn is_surrogate(cp: u32) -> bool {
    (0xD800..=0xDFFF).contains(&cp)
}

/// Code points of a valid Rust string.
#[must_use]
pub fn code_points(s: &str) -> Vec<u32> {
    s.chars().map(u32::from).collect()
}

/// `str.strip()` over code points.
#[must_use]
pub fn strip(cps: &[u32]) -> &[u32] {
    let start = cps.iter().position(|&c| !is_space(c)).unwrap_or(cps.len());
    let end = cps
        .iter()
        .rposition(|&c| !is_space(c))
        .map_or(start, |i| i + 1);
    &cps[start..end.max(start)]
}

/// Convert code points back to a Rust string when they contain no surrogates.
#[must_use]
pub fn to_string(cps: &[u32]) -> Option<String> {
    cps.iter().map(|&c| char::from_u32(c)).collect()
}

/// Lossy rendering (surrogates become U+FFFD) for ASCII-only searches.
#[must_use]
pub fn to_string_lossy(cps: &[u32]) -> String {
    cps.iter()
        .map(|&c| char::from_u32(c).unwrap_or('\u{FFFD}'))
        .collect()
}

/// Python `str` text that is either valid Unicode or carries lone surrogates.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub enum PyText {
    Utf8(String),
    CodePoints(Vec<u32>),
}

impl PyText {
    /// Build from code points, preferring the UTF-8 form when possible.
    #[must_use]
    pub fn from_code_points(cps: Vec<u32>) -> Self {
        match to_string(&cps) {
            Some(s) => Self::Utf8(s),
            None => Self::CodePoints(cps),
        }
    }
}

fn escape_code_point(out: &mut String, cp: u32) {
    if cp < 0x100 {
        let _ = write!(out, "\\x{cp:02x}");
    } else if cp < 0x10000 {
        let _ = write!(out, "\\u{cp:04x}");
    } else {
        let _ = write!(out, "\\U{cp:08x}");
    }
}

/// Encode code points as UTF-8 exactly like `str.encode("utf-8")`, or return
/// the `UnicodeEncodeError` message Python raises for lone surrogates.
pub fn encode_utf8(cps: &[u32]) -> Result<Vec<u8>, String> {
    let Some(first) = cps.iter().position(|&c| is_surrogate(c)) else {
        let s = to_string(cps).unwrap_or_default();
        return Ok(s.into_bytes());
    };
    // CPython reports the whole run of consecutive surrogates at once.
    let mut end = first;
    while end < cps.len() && is_surrogate(cps[end]) {
        end += 1;
    }
    let mut msg = String::from("'utf-8' codec can't encode ");
    if end - first == 1 {
        msg.push_str("character '");
        escape_code_point(&mut msg, cps[first]);
        let _ = write!(msg, "' in position {first}");
    } else {
        let _ = write!(msg, "characters in position {first}-{}", end - 1);
    }
    msg.push_str(": surrogates not allowed");
    Err(msg)
}

/// True when `needle` (ASCII) occurs in the code point sequence.
#[must_use]
pub fn contains_ascii(cps: &[u32], needle: &str) -> bool {
    let needle: Vec<u32> = needle.chars().map(u32::from).collect();
    if needle.is_empty() {
        return true;
    }
    cps.windows(needle.len()).any(|w| w == needle.as_slice())
}

/// Code points that Python 3.12 (Unicode 15.0) treats as unassigned but the
/// Rust standard library (newer Unicode) gives a case mapping or the
/// `Cased`/`Case_Ignorable` property. `str.lower()` leaves them unchanged and
/// they never take part in the final-sigma context.
const PY_UNASSIGNED_CASED: [(u32, u32); 55] = [
    (0x558, 0x558),
    (0x58B, 0x58C),
    (0x5C8, 0x5C9),
    (0x897, 0x897),
    (0xB53, 0xB54),
    (0x1ACF, 0x1AF0),
    (0x1C89, 0x1C8A),
    (0x208F, 0x208F),
    (0x209D, 0x209F),
    (0xA7CB, 0xA7CF),
    (0xA7D2, 0xA7D2),
    (0xA7D4, 0xA7D4),
    (0xA7DA, 0xA7DD),
    (0xA7E2, 0xA7E2),
    (0xA7F1, 0xA7F1),
    (0xAB6C, 0xAB6D),
    (0x107BB, 0x107BF),
    (0x10D4E, 0x10D4E),
    (0x10D50, 0x10D65),
    (0x10D69, 0x10D6D),
    (0x10D6F, 0x10D85),
    (0x10EC5, 0x10EC5),
    (0x10EC9, 0x10ECF),
    (0x10EF0, 0x10EFC),
    (0x113BB, 0x113C0),
    (0x113CE, 0x113CE),
    (0x113D0, 0x113D0),
    (0x113D2, 0x113D2),
    (0x113E1, 0x113E2),
    (0x11B60, 0x11B60),
    (0x11B62, 0x11B64),
    (0x11B66, 0x11B66),
    (0x11DD9, 0x11DD9),
    (0x11DF0, 0x11DF0),
    (0x11F5A, 0x11F5A),
    (0x1611E, 0x16129),
    (0x1612D, 0x1612F),
    (0x16D40, 0x16D42),
    (0x16D6B, 0x16D6C),
    (0x16EA0, 0x16EB8),
    (0x16EBB, 0x16ED3),
    (0x16FF2, 0x16FF3),
    (0x1D127, 0x1D128),
    (0x1D25B, 0x1D25C),
    (0x1D6A6, 0x1D6A6),
    (0x1DF1F, 0x1DF24),
    (0x1DF2B, 0x1DF7F),
    (0x1DF90, 0x1DF96),
    (0x1DFCD, 0x1DFFF),
    (0x1E5EE, 0x1E5EF),
    (0x1E6E3, 0x1E6E3),
    (0x1E6E6, 0x1E6E6),
    (0x1E6EE, 0x1E6EF),
    (0x1E6F5, 0x1E6F5),
    (0x1E6FF, 0x1E6FF),
];

/// Classes that drive the final-sigma rule of `str.lower()`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum SigmaClass {
    CaseIgnorable,
    Cased,
    Other,
}

fn py_unassigned_cased(cp: u32) -> bool {
    PY_UNASSIGNED_CASED
        .binary_search_by(|&(lo, hi)| {
            if hi < cp {
                std::cmp::Ordering::Less
            } else if lo > cp {
                std::cmp::Ordering::Greater
            } else {
                std::cmp::Ordering::Equal
            }
        })
        .is_ok()
}

fn ends_with_final_sigma(s: &str) -> bool {
    s.to_lowercase().ends_with('\u{3c2}')
}

/// Final-sigma class of one code point, as Python 3.12 (Unicode 15.0) sees it.
fn sigma_class(cp: u32) -> SigmaClass {
    match cp {
        // Unicode 15.0 differences against the standard library's tables.
        0x295 => return SigmaClass::Cased,
        0x1171E => return SigmaClass::CaseIgnorable,
        _ => {}
    }
    if is_surrogate(cp) || py_unassigned_cased(cp) {
        return SigmaClass::Other;
    }
    let Some(c) = char::from_u32(cp) else {
        return SigmaClass::Other;
    };
    // The standard library does not expose `Cased`/`Case_Ignorable`; probe
    // them through its own final-sigma handling instead.
    if ends_with_final_sigma(&format!("{c}\u{3a3}")) {
        SigmaClass::Cased
    } else if ends_with_final_sigma(&format!("A{c}\u{3a3}")) {
        SigmaClass::CaseIgnorable
    } else {
        SigmaClass::Other
    }
}

/// CPython `handle_capital_sigma`: whether the sigma at `i` is word-final.
fn is_final_sigma(cps: &[u32], i: usize) -> bool {
    let before = cps[..i]
        .iter()
        .rev()
        .map(|&c| sigma_class(c))
        .find(|&k| k != SigmaClass::CaseIgnorable);
    if before != Some(SigmaClass::Cased) {
        return false;
    }
    let after = cps[i + 1..]
        .iter()
        .map(|&c| sigma_class(c))
        .find(|&k| k != SigmaClass::CaseIgnorable);
    after != Some(SigmaClass::Cased)
}

/// Python 3.12 `str.lower()` over code points (lone surrogates are kept).
#[must_use]
pub fn lower_code_points(cps: &[u32]) -> Vec<u32> {
    let mut out = Vec::with_capacity(cps.len());
    for (i, &cp) in cps.iter().enumerate() {
        if cp == 0x3A3 {
            out.push(if is_final_sigma(cps, i) { 0x3C2 } else { 0x3C3 });
            continue;
        }
        match char::from_u32(cp) {
            Some(c) if !py_unassigned_cased(cp) => out.extend(c.to_lowercase().map(u32::from)),
            _ => out.push(cp),
        }
    }
    out
}

/// Python 3.12 `str.lower()`.
#[must_use]
pub fn py_lower(s: &str) -> String {
    to_string(&lower_code_points(&code_points(s))).unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decimal_digits_follow_unicode_nd() {
        assert_eq!(decimal_value(u32::from('7')), Some(7));
        assert_eq!(decimal_value(0x0663), Some(3)); // ARABIC-INDIC DIGIT THREE
        assert_eq!(decimal_value(0x1fbf9), Some(9));
        assert_eq!(decimal_value(u32::from('a')), None);
        assert_eq!(decimal_value(0x00b2), None); // SUPERSCRIPT TWO is No, not Nd
        assert_eq!(decimal_value(0x0669 + 1), None);
    }

    #[test]
    fn strip_matches_python() {
        let cps = code_points("\u{3000} a b\n\u{85}");
        assert_eq!(to_string(strip(&cps)).unwrap(), "a b");
        assert!(strip(&code_points(" \t ")).is_empty());
    }

    #[test]
    fn surrogate_encode_messages_match_cpython() {
        assert_eq!(
            encode_utf8(&[0x61, 0xD800]).unwrap_err(),
            "'utf-8' codec can't encode character '\\ud800' in position 1: surrogates not allowed"
        );
        assert_eq!(
            encode_utf8(&[0xD800, 0xDC00, 0x61]).unwrap_err(),
            "'utf-8' codec can't encode characters in position 0-1: surrogates not allowed"
        );
        assert_eq!(encode_utf8(&code_points("é")).unwrap(), "é".as_bytes());
    }

    #[test]
    fn lower_matches_python_unicode_15() {
        assert_eq!(py_lower("ABC\u{130}"), "abci\u{307}");
        // Final sigma, including case-ignorable context.
        assert_eq!(py_lower("\u{3a3}\u{391}\u{3a3}"), "\u{3c3}\u{3b1}\u{3c2}");
        assert_eq!(py_lower("A\u{3a3}.B"), "a\u{3c3}.b");
        assert_eq!(py_lower("A\u{3a3} B"), "a\u{3c2} b");
        assert_eq!(py_lower("A.\u{3a3}"), "a.\u{3c2}");
        assert_eq!(py_lower("A\u{3a3}'B"), "a\u{3c3}'b");
        // Unassigned in Unicode 15.0: unchanged and outside the sigma context.
        assert_eq!(py_lower("\u{a7cb}"), "\u{a7cb}");
        assert_eq!(py_lower("\u{1c8a}\u{3a3}"), "\u{1c8a}\u{3c3}");
        // Property differences of assigned code points.
        assert_eq!(py_lower("\u{295}\u{3a3}"), "\u{295}\u{3c2}");
        assert_eq!(py_lower("A\u{1171e}\u{3a3}"), "a\u{1171e}\u{3c2}");
        assert_eq!(
            lower_code_points(&[0x41, 0xD800, 0x3A3]),
            vec![0x61, 0xD800, 0x3C3]
        );
    }
}
