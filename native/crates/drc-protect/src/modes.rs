//! Protection mode applicators: full mask, partial mask, keyed hash and tokenization.
//!
//! Results are byte-identical to the original Python implementation for every
//! value type, including `None`, booleans, big integers, floats, containers,
//! Unicode text and host scalars kept opaque by the boundary.

use std::collections::HashMap;
use std::fmt::Write as _;

use drc_core::{Value, new_map, pyfloat, pystr};
use hmac::{Hmac, Mac};
use sha2::Sha256;

use crate::host::{HostScalar, HostTable};
use crate::text::{self, PyText};

pub const MODE_FULL_MASK: &str = "full_mask";
pub const MODE_PARTIAL_MASK: &str = "partial_mask";
pub const MODE_HASH: &str = "hash";
pub const MODE_TOKENIZATION: &str = "tokenization";
pub const MODE_DROP_FIELD: &str = "drop_field";

/// The literal written in place of masked text.
pub const MASK_LITERAL: &str = "********";

/// Identity vault tokens keyed by `(field_path.strip(), canonical_value.strip())`.
pub type TokenMap = HashMap<(String, PyText), String>;

/// Tokenization inputs for one batch.
#[derive(Debug, Clone, Copy, Default)]
pub struct TokenContext<'a> {
    /// Tokens resolved by the control plane's identity vault for this batch.
    pub token_map: Option<&'a TokenMap>,
    /// Whether a database session was available (decides the error raised on a miss).
    pub has_db: bool,
}

/// `full_mask_value`.
#[must_use]
pub fn full_mask(value: &Value, host: &HostTable) -> Value {
    match value {
        Value::Null | Value::Int(_) | Value::BigInt(_) | Value::Float(_) => Value::Null,
        Value::Bool(_) => Value::Bool(false),
        Value::Str(_) => Value::str(MASK_LITERAL),
        Value::Object(_) => Value::object(new_map()),
        Value::Array(_) => Value::array(Vec::new()),
        Value::Opaque(o) => match host.kind(o) {
            HostScalar::Int(_) | HostScalar::Float(_) => Value::Null,
            HostScalar::Str(_) | HostScalar::Other => Value::str(MASK_LITERAL),
        },
    }
}

fn literal_cps(s: &str) -> Vec<u32> {
    text::code_points(s)
}

/// `^[^@\s]+@[^@\s]+\.[^@\s]+$` on already stripped text.
fn is_email_like(cps: &[u32]) -> bool {
    let at = u32::from('@');
    if cps.iter().any(|&c| text::is_space(c)) {
        return false;
    }
    let Some(pos) = cps.iter().position(|&c| c == at) else {
        return false;
    };
    let (local, domain) = (&cps[..pos], &cps[pos + 1..]);
    if local.is_empty() || domain.contains(&at) || domain.len() < 3 {
        return false;
    }
    let dot = u32::from('.');
    domain[1..domain.len() - 1].contains(&dot)
}

fn partial_mask_email(email: &[u32]) -> Vec<u32> {
    let at = u32::from('@');
    let pos = email.iter().position(|&c| c == at).unwrap_or(email.len());
    let local = &email[..pos];
    let domain = email.get(pos + 1..).unwrap_or(&[]);
    if local.is_empty() || domain.is_empty() {
        return literal_cps(MASK_LITERAL);
    }
    let mut out = vec![local[0]];
    out.extend(literal_cps("***@"));
    let dot = u32::from('.');
    let parts: Vec<&[u32]> = domain.split(|&c| c == dot).collect();
    if parts.len() < 2 {
        out.push(domain[0]);
        out.extend(literal_cps("***"));
        return out;
    }
    let tld = parts[parts.len() - 1];
    let first_label = parts[0];
    if let Some(&first) = first_label.first() {
        out.push(first);
    }
    out.extend(literal_cps("***."));
    out.extend_from_slice(tld);
    out
}

/// `partial_mask_value` for a string given as code points.
#[must_use]
pub fn partial_mask_text(value: &[u32]) -> Vec<u32> {
    let txt = text::strip(value);
    if txt.is_empty() {
        return literal_cps(MASK_LITERAL);
    }
    if txt.contains(&u32::from('@')) && is_email_like(txt) {
        return partial_mask_email(txt);
    }
    let digits: Vec<u32> = txt
        .iter()
        .copied()
        .filter(|&c| text::is_decimal(c))
        .collect();
    if digits.len() >= 7 {
        let mut out = literal_cps("***");
        out.extend_from_slice(&digits[digits.len() - 4..]);
        return out;
    }
    if txt.len() <= 4 {
        return literal_cps(MASK_LITERAL);
    }
    let mut out = literal_cps("*******");
    out.extend_from_slice(&txt[txt.len() - 4..]);
    out
}

fn text_value(cps: Vec<u32>, host: &mut HostTable) -> Value {
    match PyText::from_code_points(cps) {
        PyText::Utf8(s) => Value::str(s),
        PyText::CodePoints(cps) => host.synthesize(cps),
    }
}

/// `partial_mask_value`.
pub fn partial_mask(value: &Value, host: &mut HostTable) -> Value {
    match value {
        Value::Str(s) => text_value(partial_mask_text(&text::code_points(s)), host),
        Value::Opaque(o) => match host.kind(o) {
            HostScalar::Str(cps) => {
                let masked = partial_mask_text(cps);
                text_value(masked, host)
            }
            _ => full_mask(value, host),
        },
        _ => full_mask(value, host),
    }
}

/// HMAC-SHA256 hex digest (`hmac.new(key, msg, hashlib.sha256).hexdigest()`).
#[must_use]
pub fn hmac_sha256_hex(key: &[u8], msg: &[u8]) -> String {
    let mut mac =
        <Hmac<Sha256> as Mac>::new_from_slice(key).expect("HMAC accepts keys of any length");
    mac.update(msg);
    let digest = mac.finalize().into_bytes();
    let mut out = String::with_capacity(digest.len() * 2);
    for byte in digest {
        let _ = write!(out, "{byte:02x}");
    }
    out
}

/// `hash_mask_value`; a string with lone surrogates fails like `str.encode("utf-8")`.
pub fn hash_mask(value: &Value, hmac_key: &[u8], host: &HostTable) -> Result<Value, String> {
    let bytes = match value {
        Value::Str(s) => s.as_bytes().to_vec(),
        Value::Opaque(o) => match host.kind(o) {
            HostScalar::Str(cps) => text::encode_utf8(cps)?,
            _ => return Ok(full_mask(value, host)),
        },
        _ => return Ok(full_mask(value, host)),
    };
    Ok(Value::str(format!(
        "sha256:{}",
        hmac_sha256_hex(hmac_key, &bytes)
    )))
}

/// `tokenizable_text`: canonical text identifying a value in the identity vault.
///
/// Strings (stripped) and plain numbers are tokenizable; booleans, `None`,
/// containers and other host objects are not.
#[must_use]
pub fn tokenizable_text(value: &Value, host: &HostTable) -> Option<PyText> {
    match value {
        Value::Str(s) => Some(PyText::Utf8(pystr::strip(s).to_owned())),
        Value::Int(i) => Some(PyText::Utf8(i.to_string())),
        Value::BigInt(digits) => Some(PyText::Utf8(digits.to_string())),
        Value::Float(f) => Some(PyText::Utf8(pyfloat::repr(*f))),
        Value::Opaque(o) => match host.kind(o) {
            HostScalar::Str(cps) => Some(PyText::from_code_points(text::strip(cps).to_vec())),
            HostScalar::Int(t) | HostScalar::Float(t) => Some(PyText::Utf8(t.clone())),
            HostScalar::Other => None,
        },
        Value::Null | Value::Bool(_) | Value::Array(_) | Value::Object(_) => None,
    }
}

fn is_empty_text(t: &PyText) -> bool {
    match t {
        PyText::Utf8(s) => s.is_empty(),
        PyText::CodePoints(c) => c.is_empty(),
    }
}

/// `tokenize_value` against the batch token map resolved by the control plane.
pub fn tokenize(
    value: &Value,
    field_path: &str,
    tokens: TokenContext<'_>,
    host: &HostTable,
) -> Result<Value, String> {
    if value.is_null() {
        return Ok(Value::Null);
    }
    let text_value = match tokenizable_text(value, host) {
        Some(t) if !is_empty_text(&t) => t,
        _ => return Ok(full_mask(value, host)),
    };
    if let Some(map) = tokens.token_map {
        let stripped = match &text_value {
            PyText::Utf8(t) => PyText::Utf8(pystr::strip(t).to_owned()),
            PyText::CodePoints(c) => PyText::from_code_points(text::strip(c).to_vec()),
        };
        let key = (pystr::strip(field_path).to_owned(), stripped);
        if let Some(token) = map.get(&key) {
            return Ok(Value::str(token));
        }
    }
    if !tokens.has_db {
        return Err("database session required for tokenization".to_owned());
    }
    if !pystr::strip(field_path).starts_with('$') {
        return Err("field_path must start with $".to_owned());
    }
    // Every tokenizable target is collected and resolved before masking, so a
    // miss here means the vault did not return a token: never deliver the value.
    Err("identity vault token missing for tokenization".to_owned())
}

/// Apply one non-drop protection mode to a value.
pub fn apply_mode(
    value: &Value,
    mode: &str,
    hmac_key: &[u8],
    field_path: &str,
    tokens: TokenContext<'_>,
    host: &mut HostTable,
) -> Result<Value, String> {
    match mode {
        MODE_FULL_MASK => Ok(full_mask(value, host)),
        MODE_PARTIAL_MASK => Ok(partial_mask(value, host)),
        MODE_HASH => hash_mask(value, hmac_key, host),
        MODE_TOKENIZATION => tokenize(value, field_path, tokens, host),
        other => Err(format!(
            "unsupported protection_mode: {}",
            pystr::repr(other)
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pm(s: &str) -> String {
        text::to_string(&partial_mask_text(&text::code_points(s))).unwrap()
    }

    #[test]
    fn full_mask_by_type() {
        let host = HostTable::default();
        assert_eq!(full_mask(&Value::str("x"), &host), Value::str(MASK_LITERAL));
        assert_eq!(full_mask(&Value::Int(42), &host), Value::Null);
        assert_eq!(
            full_mask(
                &Value::BigInt("123456789012345678901234567890".into()),
                &host
            ),
            Value::Null
        );
        assert_eq!(full_mask(&Value::Bool(true), &host), Value::Bool(false));
        assert_eq!(full_mask(&Value::Float(1.5), &host), Value::Null);
        assert_eq!(
            full_mask(&Value::array(vec![Value::Int(1)]), &host),
            Value::array(vec![])
        );
    }

    #[test]
    fn partial_mask_cases() {
        assert_eq!(pm("alice@example.com"), "a***@e***.com");
        assert_eq!(pm("+1-555-123-4567"), "***4567");
        assert_eq!(pm("abcdefghij"), "*******ghij");
        assert_eq!(pm("abcd"), MASK_LITERAL);
        assert_eq!(pm("   "), MASK_LITERAL);
        assert_eq!(pm("a@.b.c"), "a***@***.c");
        assert_eq!(pm("a@b.c."), "a***@b***.");
        assert_eq!(pm("a b@c.d"), "*******@c.d");
        assert_eq!(
            pm("\u{0661}\u{0662}\u{0663}\u{0664}\u{0665}\u{0666}\u{0667}"),
            "***\u{0664}\u{0665}\u{0666}\u{0667}"
        );
        assert_eq!(pm(" héllo wörld "), "*******örld");
    }

    #[test]
    fn hash_matches_python_hmac() {
        // hmac.new(b"7:salt", "same".encode(), hashlib.sha256).hexdigest()
        let host = HostTable::default();
        let v = hash_mask(&Value::str("same"), b"7:salt", &host).unwrap();
        assert_eq!(
            v,
            Value::str(format!("sha256:{}", hmac_sha256_hex(b"7:salt", b"same")))
        );
        assert_eq!(
            hmac_sha256_hex(b"key", b"The quick brown fox jumps over the lazy dog"),
            "f7bc83f430538424b13298e6aa6fb143ef4d59a14946175997479dbc2d1a3cd8"
        );
    }

    #[test]
    fn unsupported_mode_message() {
        let mut host = HostTable::default();
        let err = apply_mode(
            &Value::str("x"),
            "nope",
            b"k",
            "$.a",
            TokenContext::default(),
            &mut host,
        )
        .unwrap_err();
        assert_eq!(err, "unsupported protection_mode: 'nope'");
    }

    #[test]
    fn tokenization_uses_vault_map_and_fails_closed() {
        let host = HostTable::default();
        let mut map = TokenMap::new();
        map.insert(
            ("$.id".into(), PyText::Utf8("42".into())),
            "USER_000001".into(),
        );
        map.insert(
            ("$.id".into(), PyText::CodePoints(vec![0x78, 0xD800])),
            "USER_000002".into(),
        );
        let ctx = TokenContext {
            token_map: Some(&map),
            has_db: true,
        };
        assert_eq!(
            tokenize(&Value::Int(42), " $.id ", ctx, &host).unwrap(),
            Value::str("USER_000001")
        );
        assert_eq!(
            tokenize(&Value::Bool(true), "$.id", ctx, &host).unwrap(),
            Value::Bool(false)
        );
        assert_eq!(
            tokenize(&Value::str("  "), "$.id", ctx, &host).unwrap(),
            Value::str(MASK_LITERAL)
        );
        assert!(tokenize(&Value::Int(7), "$.id", ctx, &host).is_err());
        let surrogate = HostTable::new(vec![HostScalar::Str(vec![0x20, 0x78, 0xD800])]);
        let opaque = Value::Opaque(std::sync::Arc::new(drc_core::Opaque {
            id: 0,
            type_name: "str".into(),
        }));
        assert_eq!(
            tokenize(&opaque, "$.id", ctx, &surrogate).unwrap(),
            Value::str("USER_000002")
        );
        let no_db = TokenContext {
            token_map: None,
            has_db: false,
        };
        assert_eq!(
            tokenize(&Value::str("x"), "$.id", no_db, &host).unwrap_err(),
            "database session required for tokenization"
        );
    }
}
