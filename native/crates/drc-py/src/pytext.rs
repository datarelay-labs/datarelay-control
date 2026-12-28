//! Python `str()` / `str.strip()` semantics over generalized UTF-8.
//!
//! Python strings may hold lone surrogates; they are carried as generalized
//! UTF-8 (surrogates encoded like ordinary code points) together with a flag
//! so the final Python object is rebuilt losslessly.

use drc_core::json::decode_code_point;
use drc_core::{pyfloat, pystr};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyFloat, PyInt, PyString};

use crate::pyjson::str_data;

/// Text with a flag telling whether it holds surrogate code points.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Wtf8 {
    pub bytes: Vec<u8>,
    pub surrogates: bool,
}

impl Wtf8 {
    pub fn push(&mut self, other: &[u8], surrogates: bool) {
        self.bytes.extend_from_slice(other);
        self.surrogates |= surrogates;
    }

    pub fn to_pystr<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyString>> {
        crate::pyjson::wtf8_to_pystr(py, &self.bytes, self.surrogates)
    }
}

/// Append `str(obj)` to `out` (fast paths for exact built-in scalars).
pub fn push_str_of(obj: &Bound<'_, PyAny>, out: &mut Wtf8) -> PyResult<()> {
    if obj.is_exact_instance_of::<PyString>() {
        let mut scratch = Vec::new();
        let (data, surrogates) = str_data(obj.cast::<PyString>()?, &mut scratch)?;
        out.push(data, surrogates);
        return Ok(());
    }
    if obj.is_exact_instance_of::<PyBool>() {
        out.push(if obj.is_truthy()? { b"True" } else { b"False" }, false);
        return Ok(());
    }
    if obj.is_exact_instance_of::<PyInt>() {
        if let Ok(v) = obj.extract::<i64>() {
            out.push(v.to_string().as_bytes(), false);
            return Ok(());
        }
    }
    if obj.is_exact_instance_of::<PyFloat>() {
        out.push(pyfloat::repr(obj.extract::<f64>()?).as_bytes(), false);
        return Ok(());
    }
    let text = obj.str()?;
    let mut scratch = Vec::new();
    let (data, surrogates) = str_data(&text, &mut scratch)?;
    out.push(data, surrogates);
    Ok(())
}

/// `str(obj)` as generalized UTF-8.
pub fn str_of(obj: &Bound<'_, PyAny>) -> PyResult<Wtf8> {
    let mut out = Wtf8::default();
    push_str_of(obj, &mut out)?;
    Ok(out)
}

fn is_space_at(bytes: &[u8], i: usize) -> (bool, usize) {
    let (cp, n) = decode_code_point(bytes, i);
    (char::from_u32(cp).is_some_and(pystr::is_space), n)
}

/// `str.rstrip()` (Unicode whitespace) over generalized UTF-8.
#[must_use]
pub fn rstrip(bytes: &[u8]) -> &[u8] {
    let mut end = 0;
    let mut i = 0;
    while i < bytes.len() {
        let (space, n) = is_space_at(bytes, i);
        i += n;
        if !space {
            end = i;
        }
    }
    &bytes[..end]
}

/// `str.strip()` (Unicode whitespace) over generalized UTF-8.
#[must_use]
pub fn strip(bytes: &[u8]) -> &[u8] {
    let mut start = 0;
    while start < bytes.len() {
        let (space, n) = is_space_at(bytes, start);
        if !space {
            break;
        }
        start += n;
    }
    rstrip(&bytes[start..])
}

/// True when the generalized UTF-8 text holds a surrogate code point.
#[must_use]
pub fn has_surrogates(bytes: &[u8]) -> bool {
    bytes
        .windows(2)
        .any(|w| w[0] == 0xED && (0xA0..=0xBF).contains(&w[1]))
}

/// Current UTC time as `(year, month, day, hour, minute, second, microsecond)`,
/// truncated to microseconds like `datetime.now(timezone.utc)`.
#[must_use]
pub fn utc_now() -> (i64, u32, u32, u32, u32, u32, u32) {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default();
    let secs = i64::try_from(now.as_secs()).unwrap_or(0);
    let micros = now.subsec_micros();
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    // Howard Hinnant's civil_from_days.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    #[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
    (
        year,
        month as u32,
        day as u32,
        (rem / 3600) as u32,
        ((rem % 3600) / 60) as u32,
        (rem % 60) as u32,
        micros,
    )
}

/// `datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")`.
#[must_use]
pub fn utc_now_seconds_z() -> String {
    let (y, mo, d, h, mi, s, _) = utc_now();
    format!("{y:04}-{mo:02}-{d:02}T{h:02}:{mi:02}:{s:02}Z")
}

/// `datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")`.
#[must_use]
pub fn utc_now_isoformat_z() -> String {
    let (y, mo, d, h, mi, s, us) = utc_now();
    if us == 0 {
        format!("{y:04}-{mo:02}-{d:02}T{h:02}:{mi:02}:{s:02}Z")
    } else {
        format!("{y:04}-{mo:02}-{d:02}T{h:02}:{mi:02}:{s:02}.{us:06}Z")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strip_follows_python_whitespace() {
        assert_eq!(strip(" \t a b \u{3000}\n".as_bytes()), b"a b");
        assert_eq!(rstrip("x\u{1c}\u{85}".as_bytes()), b"x");
        assert_eq!(rstrip("x\u{200b}".as_bytes()), "x\u{200b}".as_bytes());
        // Encoded surrogate (U+D800) is not whitespace.
        assert_eq!(strip(&[b' ', 0xED, 0xA0, 0x80, b' ']), &[0xED, 0xA0, 0x80]);
        assert!(has_surrogates(&[b'a', 0xED, 0xA0, 0x80]));
        assert!(!has_surrogates("\u{d7ff}".as_bytes()));
    }

    #[test]
    fn now_is_well_formed() {
        let text = utc_now_seconds_z();
        assert_eq!(text.len(), 20);
        assert!(text.ends_with('Z'));
        let iso = utc_now_isoformat_z();
        assert!(iso.len() == 20 || iso.len() == 27);
    }
}
