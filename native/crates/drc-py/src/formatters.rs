//! Destination wire formatting: compact JSON lines, `{{placeholder}}` message
//! prefixes, webhook bodies and RFC 5424 messages.
//!
//! Configuration (whether a prefix is enabled, which template, RFC 5424 header
//! fields) is resolved by the Python control plane once per batch; every
//! per-event step runs here in one call per batch.

use drc_core::json::decode_code_point;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList, PyString};

use crate::pyjson::{DumpsOptions, Encoder, str_data};
use crate::pytext::{self, Wtf8};

const UTF8_BOM: &[u8] = b"\xef\xbb\xbf";
const MAX_RFC5425_FRAME: usize = 1024 * 1024;

/// One piece of a compiled prefix template.
enum Segment<'py> {
    Literal(Vec<u8>),
    Timestamp,
    Context(Wtf8),
    EventField(Bound<'py, PyString>),
}

/// A `{{...}}` template compiled once per batch, with its context resolved.
pub struct PrefixTemplate<'py> {
    segments: Vec<Segment<'py>>,
    /// `timestamp_iso` from the context (stripped); `None` means "now" per event.
    fixed_timestamp: Option<Wtf8>,
}

fn ctx_get<'py>(ctx: Option<&Bound<'py, PyAny>>, key: &str) -> PyResult<Option<Bound<'py, PyAny>>> {
    let Some(ctx) = ctx else { return Ok(None) };
    let value = ctx.call_method1("get", (key,))?;
    Ok(if value.is_none() { None } else { Some(value) })
}

/// `_safe_str(ctx.get(key, ""))` / `_safe_str(v) if v is not None else ""`.
fn ctx_text(ctx: Option<&Bound<'_, PyAny>>, key: &str) -> PyResult<Wtf8> {
    match ctx_get(ctx, key)? {
        Some(value) => pytext::str_of(&value),
        None => Ok(Wtf8::default()),
    }
}

impl<'py> PrefixTemplate<'py> {
    /// Compile `template` against `context` (a `MessagePrefixResolveContext` mapping or `None`).
    pub fn compile(
        template: &Bound<'py, PyString>,
        context: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Self> {
        let py = template.py();
        // `ctx = context or {}`
        let ctx = match context {
            Some(c) if c.is_truthy()? => Some(c),
            _ => None,
        };
        // `str(ctx.get("timestamp_iso") or "").strip() or _utc_now_iso()`
        let fixed_timestamp = match ctx_get(ctx, "timestamp_iso")? {
            Some(v) if v.is_truthy()? => {
                let text = pytext::str_of(&v)?;
                let stripped = pytext::strip(&text.bytes).to_vec();
                if stripped.is_empty() {
                    None
                } else {
                    let surrogates = pytext::has_surrogates(&stripped);
                    Some(Wtf8 {
                        bytes: stripped,
                        surrogates,
                    })
                }
            }
            _ => None,
        };

        let mut scratch = Vec::new();
        let (data, _) = str_data(template, &mut scratch)?;
        let data = data.to_vec();
        let mut segments = Vec::new();
        let mut literal = Vec::new();
        let mut i = 0;
        // Equivalent of `re.sub(r"\{\{\s*([^}]+?)\s*\}\}", ...)`: the placeholder body is
        // everything up to the first `}` and must be non-empty and followed by `}}`.
        while i < data.len() {
            let close = if data[i..].starts_with(b"{{") {
                data[i + 2..]
                    .iter()
                    .position(|b| *b == b'}')
                    .map(|rel| i + 2 + rel)
            } else {
                None
            };
            if let Some(close) = close {
                if close > i + 2 && data.get(close + 1) == Some(&b'}') {
                    if !literal.is_empty() {
                        segments.push(Segment::Literal(std::mem::take(&mut literal)));
                    }
                    let key = pytext::strip(&data[i + 2..close]);
                    if let Some(segment) = Self::placeholder(py, key, ctx)? {
                        segments.push(segment);
                    }
                    i = close + 2;
                    continue;
                }
            }
            let (_, n) = decode_code_point(&data, i);
            literal.extend_from_slice(&data[i..i + n]);
            i += n;
        }
        if !literal.is_empty() {
            segments.push(Segment::Literal(literal));
        }
        Ok(Self {
            segments,
            fixed_timestamp,
        })
    }

    fn placeholder(
        py: Python<'py>,
        key: &[u8],
        ctx: Option<&Bound<'py, PyAny>>,
    ) -> PyResult<Option<Segment<'py>>> {
        let context = |name: &str| -> PyResult<Option<Segment<'py>>> {
            let text = ctx_text(ctx, name)?;
            Ok(if text.bytes.is_empty() {
                None
            } else {
                Some(Segment::Context(text))
            })
        };
        match key {
            b"timestamp" => Ok(Some(Segment::Timestamp)),
            b"stream.name" => context("stream_name"),
            b"stream.id" => context("stream_id"),
            b"destination.name" => context("destination_name"),
            b"destination.type" => context("destination_type"),
            b"route.id" => context("route_id"),
            _ => {
                let Some(field) = key.strip_prefix(b"event.") else {
                    return Ok(None);
                };
                let field = pytext::strip(field);
                if field.is_empty() {
                    return Ok(None);
                }
                let name = crate::pyjson::wtf8_to_pystr(py, field, pytext::has_surrogates(field))?;
                Ok(Some(Segment::EventField(name)))
            }
        }
    }

    /// `resolve_message_prefix_template(template, event=event, context=context)` appended to `out`.
    pub fn render(&self, event: &Bound<'py, PyAny>, out: &mut Wtf8) -> PyResult<()> {
        let mut now: Option<String> = None;
        for segment in &self.segments {
            match segment {
                Segment::Literal(bytes) => out.push(bytes, pytext::has_surrogates(bytes)),
                Segment::Context(text) => out.push(&text.bytes, text.surrogates),
                Segment::Timestamp => match &self.fixed_timestamp {
                    Some(ts) => out.push(&ts.bytes, ts.surrogates),
                    None => {
                        let ts = now.get_or_insert_with(pytext::utc_now_seconds_z);
                        out.push(ts.as_bytes(), false);
                    }
                },
                Segment::EventField(name) => {
                    let raw = if event.is_exact_instance_of::<PyDict>() {
                        event.cast::<PyDict>()?.get_item(name)?
                    } else {
                        let value = event.call_method1("get", (name,))?;
                        if value.is_none() { None } else { Some(value) }
                    };
                    if let Some(raw) = raw.filter(|v| !v.is_none()) {
                        pytext::push_str_of(&raw, out)?;
                    }
                }
            }
        }
        Ok(())
    }
}

/// `_escape_syslog_prefix_controls`: C0, DEL, NEL and Unicode line separators as `\uXXXX`.
fn escape_syslog_controls(text: &Wtf8) -> Wtf8 {
    let mut out = Wtf8 {
        bytes: Vec::with_capacity(text.bytes.len()),
        surrogates: text.surrogates,
    };
    let mut i = 0;
    while i < text.bytes.len() {
        let (cp, n) = decode_code_point(&text.bytes, i);
        if cp < 32 || matches!(cp, 0x7F | 0x85 | 0x2028 | 0x2029) {
            out.bytes
                .extend_from_slice(format!("\\u{cp:04x}").as_bytes());
        } else {
            out.bytes.extend_from_slice(&text.bytes[i..i + n]);
        }
        i += n;
    }
    out
}

/// `f"{prefix.rstrip()} {payload}"` appended to `out`.
fn push_prefixed(out: &mut Wtf8, prefix: &Wtf8, payload: &[u8], payload_surrogates: bool) {
    out.push(pytext::rstrip(&prefix.bytes), prefix.surrogates);
    out.bytes.push(b' ');
    out.push(payload, payload_surrogates);
}

/// `json.dumps(event, separators=(",", ":"))`.
#[pyfunction]
pub fn compact_event_json<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyString>> {
    let opts = DumpsOptions::compact();
    Encoder::new(&opts).encode(event)?.to_pystr(py)
}

fn events_iter<'py>(events: &Bound<'py, PyAny>) -> PyResult<Vec<Bound<'py, PyAny>>> {
    events.try_iter()?.collect()
}

/// Destination wire lines, one per event: compact JSON, or (when `template` is
/// set) `"<resolved prefix>.rstrip() <compact JSON>"`. `escape_controls` applies
/// the Syslog prefix control-character escaping.
#[pyfunction]
#[pyo3(signature = (events, template=None, context=None, escape_controls=false))]
pub fn format_delivery_lines<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
    template: Option<Bound<'py, PyString>>,
    context: Option<Bound<'py, PyAny>>,
    escape_controls: bool,
) -> PyResult<Bound<'py, PyList>> {
    let opts = DumpsOptions::compact();
    let mut encoder = Encoder::new(&opts);
    let compiled = match &template {
        Some(t) => Some(PrefixTemplate::compile(t, context.as_ref())?),
        None => None,
    };
    let out = PyList::empty(py);
    for event in events_iter(events)? {
        // The payload is encoded before the prefix is resolved (error precedence).
        let payload = encoder.encode(&event)?;
        let Some(compiled) = &compiled else {
            out.append(payload.to_pystr(py)?)?;
            continue;
        };
        let mut prefix = Wtf8::default();
        compiled.render(&event, &mut prefix)?;
        if escape_controls {
            prefix = escape_syslog_controls(&prefix);
        }
        let mut line = Wtf8::default();
        push_prefixed(&mut line, &prefix, &payload.bytes, payload.surrogates);
        out.append(line.to_pystr(py)?)?;
    }
    Ok(out)
}

/// `resolve_message_prefix_template(template, event=event, context=context)`.
#[pyfunction]
#[pyo3(signature = (template, event, context=None))]
pub fn resolve_message_prefix<'py>(
    py: Python<'py>,
    template: &Bound<'py, PyString>,
    event: &Bound<'py, PyAny>,
    context: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyString>> {
    let compiled = PrefixTemplate::compile(template, context.as_ref())?;
    let mut out = Wtf8::default();
    compiled.render(event, &mut out)?;
    out.to_pystr(py)
}

/// Webhook text body for prefixed delivery:
/// `"\n".join(f"{resolve(...).rstrip()} {compact_json(e)}" for e in events).encode("utf-8")`.
#[pyfunction]
#[pyo3(signature = (events, template, context=None))]
pub fn webhook_prefixed_body<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
    template: &Bound<'py, PyString>,
    context: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyBytes>> {
    let opts = DumpsOptions::compact();
    let mut encoder = Encoder::new(&opts);
    let compiled = PrefixTemplate::compile(template, context.as_ref())?;
    let mut body = Wtf8::default();
    for (idx, event) in events_iter(events)?.into_iter().enumerate() {
        // The prefix is resolved before the payload is encoded (f-string order).
        let mut prefix = Wtf8::default();
        compiled.render(&event, &mut prefix)?;
        let payload = encoder.encode(&event)?;
        if idx > 0 {
            body.bytes.push(b'\n');
        }
        push_prefixed(&mut body, &prefix, &payload.bytes, payload.surrogates);
    }
    if body.surrogates {
        // Raise the exact `UnicodeEncodeError` of `text.encode("utf-8")`.
        let text = body.to_pystr(py)?;
        return Ok(text
            .call_method1("encode", ("utf-8",))?
            .cast_into::<PyBytes>()?);
    }
    Ok(PyBytes::new(py, &body.bytes))
}

/// RFC 5424 messages (one per event) for RFC 5425 framing.
///
/// `header_head` is `"<PRI>1 "`, `header_tail` is `" HOST APP PROCID MSGID - "`;
/// `timestamp` is the validated RFC 3339 stamp, or `None` for the current UTC
/// time per event (`datetime.now(timezone.utc).isoformat()` with `Z`).
#[pyfunction]
#[pyo3(signature = (events, header_head, header_tail, timestamp=None))]
pub fn rfc5424_messages<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
    header_head: &str,
    header_tail: &str,
    timestamp: Option<&str>,
) -> PyResult<Bound<'py, PyList>> {
    let opts = DumpsOptions::strict_unicode_compact();
    let mut encoder = Encoder::new(&opts);
    let out = PyList::empty(py);
    for event in events_iter(events)? {
        if !event.is_instance_of::<PyDict>() {
            return Err(PyValueError::new_err(
                "Syslog RFC event must be a JSON object",
            ));
        }
        let stamp = match timestamp {
            Some(ts) => ts.to_owned(),
            None => pytext::utc_now_isoformat_z(),
        };
        let encoded = encoder.encode(&event)?;
        let msg = encoded.to_utf8_bytes(py)?;
        let msg = msg.as_bytes();
        let mut wire = Vec::with_capacity(
            header_head.len() + stamp.len() + header_tail.len() + UTF8_BOM.len() + msg.len(),
        );
        wire.extend_from_slice(header_head.as_bytes());
        wire.extend_from_slice(stamp.as_bytes());
        wire.extend_from_slice(header_tail.as_bytes());
        wire.extend_from_slice(UTF8_BOM);
        wire.extend_from_slice(msg);
        if wire.len() > MAX_RFC5425_FRAME {
            return Err(PyValueError::new_err(
                "RFC 5425 Syslog message exceeds standard-mode size limit",
            ));
        }
        out.append(PyBytes::new(py, &wire))?;
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn syslog_control_escaping_matches_python() {
        let text = Wtf8 {
            bytes: "a\r\nb\u{7f}\u{85}\u{2028}\u{2029}\u{1f600}"
                .as_bytes()
                .to_vec(),
            surrogates: false,
        };
        let out = escape_syslog_controls(&text);
        assert_eq!(
            String::from_utf8(out.bytes).unwrap(),
            "a\\u000d\\u000ab\\u007f\\u0085\\u2028\\u2029\u{1f600}"
        );
    }
}
