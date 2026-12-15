//! Per-event runtime bookkeeping on payloads: delivery fingerprints, checkpoint
//! anchors, classification stamping, stream dedup keys and transport metadata
//! propagation. Each function processes a whole batch per call.

use std::collections::HashMap;
use std::fmt::Write as _;

use drc_plane::paths;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};
use sha2::{Digest, Sha256};

use crate::convert::Boundary;
use crate::pyjson::{DumpsOptions, Encoder, str_data};
use crate::pytext::{self, Wtf8};

const FINGERPRINT_HEX_LEN: usize = 32;
const INTERNAL_META_PREFIX: &[u8] = b"__gdc_";
const CLASSIFICATION_LEVEL_FIELD: &str = "classification_level";
const CLASSIFICATION_LEVEL_GDC_FIELD: &str = "classification_level_gdc";
const DEDUP_KEY_META: &str = "__gdc_dedup_key";
const DEDUP_QUEUE_ID_META: &str = "__gdc_dedup_queue_id";

/// Transport locator fields carried from raw to transformed events, in order.
const TRANSPORT_META_KEYS: &[&str] = &[
    "s3_bucket",
    "s3_key",
    "s3_last_modified",
    "s3_etag",
    "s3_size",
    "gdc_db_watermark",
    "gdc_db_order_value",
    "remote_path",
    "remote_mtime",
    "remote_size",
    "gdc_remote_path",
    "gdc_remote_mtime",
    "gdc_remote_size",
    "gdc_remote_offset",
    "gdc_remote_hash",
    "gdc_remote_protocol",
    "gdc_remote_host",
    DEDUP_KEY_META,
    DEDUP_QUEUE_ID_META,
];

/// `json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)`.
fn canonical_options(py: Python<'_>) -> DumpsOptions<'_> {
    DumpsOptions {
        ensure_ascii: false,
        sort_keys: true,
        default: Some(py.get_type::<PyString>().into_any()),
        ..DumpsOptions::compact()
    }
}

/// `hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]` of the canonical JSON.
fn canonical_digest<'py>(
    py: Python<'py>,
    encoder: &mut Encoder<'_, 'py>,
    value: &Bound<'py, PyAny>,
) -> PyResult<String> {
    let encoded = encoder.encode(value)?;
    let hash = if encoded.surrogates {
        // Raises the `UnicodeEncodeError` of `text.encode("utf-8")`.
        Sha256::digest(encoded.to_utf8_bytes(py)?.as_bytes())
    } else {
        Sha256::digest(&encoded.bytes)
    };
    let mut hex = String::with_capacity(FINGERPRINT_HEX_LEN);
    for byte in &hash[..FINGERPRINT_HEX_LEN / 2] {
        let _ = write!(hex, "{byte:02x}");
    }
    Ok(hex)
}

fn mapping_items<'py>(
    dict: &Bound<'py, PyDict>,
) -> PyResult<Vec<(Bound<'py, PyAny>, Bound<'py, PyAny>)>> {
    if dict.is_exact_instance_of::<PyDict>() {
        return Ok(dict.iter().collect());
    }
    dict.call_method0("items")?
        .try_iter()?
        .map(|item| {
            let item = item?;
            let pair = item.cast::<PyTuple>()?;
            Ok((pair.get_item(0)?, pair.get_item(1)?))
        })
        .collect()
}

fn is_internal_key(key: &Bound<'_, PyAny>) -> PyResult<bool> {
    let Ok(text) = key.cast::<PyString>() else {
        return Ok(false);
    };
    let mut scratch = Vec::new();
    Ok(str_data(text, &mut scratch)?
        .0
        .starts_with(INTERNAL_META_PREFIX))
}

/// Stable, occurrence-aware fingerprints for source events in batch order.
///
/// Runtime-injected `__gdc_*` keys are excluded; identical events get
/// `<hash>`, `<hash>#1`, ... so duplicates stay distinguishable.
#[pyfunction]
pub fn event_fingerprints<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyList>> {
    let opts = canonical_options(py);
    let mut encoder = Encoder::new(&opts);
    let mut seen: HashMap<String, usize> = HashMap::new();
    let out = PyList::empty(py);
    for event in events.try_iter()? {
        let event = event?;
        let digest = if let Ok(dict) = event.cast::<PyDict>() {
            let payload = PyDict::new(py);
            for (key, value) in mapping_items(dict)? {
                if !is_internal_key(&key)? {
                    payload.set_item(key, value)?;
                }
            }
            canonical_digest(py, &mut encoder, payload.as_any())?
        } else {
            canonical_digest(py, &mut encoder, &event)?
        };
        let occurrence = seen.entry(digest.clone()).or_insert(0);
        let text = if *occurrence == 0 {
            digest
        } else {
            format!("{digest}#{occurrence}")
        };
        *occurrence += 1;
        out.append(text)?;
    }
    Ok(out)
}

/// Stable identity of a checkpoint window: `sha256(canonical_json(base or None))[:32]`.
#[pyfunction]
pub fn checkpoint_anchor(py: Python<'_>, base_checkpoint: &Bound<'_, PyAny>) -> PyResult<String> {
    let opts = canonical_options(py);
    let mut encoder = Encoder::new(&opts);
    if base_checkpoint.is_truthy()? {
        canonical_digest(py, &mut encoder, base_checkpoint)
    } else {
        canonical_digest(py, &mut encoder, &py.None().into_bound(py))
    }
}

/// Stamp `level` on every dict event (`classification_level`, or
/// `classification_level_gdc` when the event already carries the former).
/// Returns the number of stamped events.
#[pyfunction]
pub fn stamp_classification_level(
    events: &Bound<'_, PyAny>,
    level: &Bound<'_, PyAny>,
) -> PyResult<usize> {
    let mut stamped = 0;
    for event in events.try_iter()? {
        let event = event?;
        if !event.is_instance_of::<PyDict>() {
            continue;
        }
        if event.contains(CLASSIFICATION_LEVEL_FIELD)? {
            event.set_item(CLASSIFICATION_LEVEL_GDC_FIELD, level)?;
        } else {
            event.set_item(CLASSIFICATION_LEVEL_FIELD, level)?;
        }
        stamped += 1;
    }
    Ok(stamped)
}

fn mapping_get<'py>(event: &Bound<'py, PyAny>, key: &str) -> PyResult<Option<Bound<'py, PyAny>>> {
    let value = if event.is_exact_instance_of::<PyDict>() {
        event.cast::<PyDict>()?.get_item(key)?
    } else {
        Some(event.call_method1("get", (key,))?)
    };
    Ok(value.filter(|v| !v.is_none()))
}

/// `read_classification_level(event)` for every event: `str` of
/// `classification_level_gdc`, else of `classification_level`, else `None`.
/// With `dicts_only`, non-dict entries yield `None` instead of being read.
#[pyfunction]
#[pyo3(signature = (events, dicts_only=true))]
pub fn classification_level_values<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
    dicts_only: bool,
) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for event in events.try_iter()? {
        let event = event?;
        if dicts_only && !event.is_instance_of::<PyDict>() {
            out.append(py.None())?;
            continue;
        }
        let raw = match mapping_get(&event, CLASSIFICATION_LEVEL_GDC_FIELD)? {
            Some(v) => Some(v),
            None => mapping_get(&event, CLASSIFICATION_LEVEL_FIELD)?,
        };
        match raw {
            Some(v) => out.append(pytext::str_of(&v)?.to_pystr(py)?)?,
            None => out.append(py.None())?,
        }
    }
    Ok(out)
}

/// `_normalize_key_value`: stripped `str()` of a str/int/float/bool, else `None`.
fn normalize_key<'py>(
    py: Python<'py>,
    value: Option<&Bound<'py, PyAny>>,
) -> PyResult<Option<Bound<'py, PyString>>> {
    let Some(value) = value else { return Ok(None) };
    if value.is_none() {
        return Ok(None);
    }
    let scalar = value.is_instance_of::<PyString>()
        || value.is_instance_of::<PyInt>()
        || value.is_instance_of::<PyFloat>()
        || value.is_instance_of::<PyBool>();
    if !scalar {
        return Ok(None);
    }
    let text = pytext::str_of(value)?;
    let stripped = pytext::strip(&text.bytes);
    if stripped.is_empty() {
        return Ok(None);
    }
    let out = Wtf8 {
        bytes: stripped.to_vec(),
        surrogates: text.surrogates && pytext::has_surrogates(stripped),
    };
    Ok(Some(out.to_pystr(py)?))
}

/// `extract_one(event, path, default=None)`; any failure is reported as `Err`.
fn extract_path<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    path: &str,
) -> PyResult<Option<Bound<'py, PyAny>>> {
    let mut boundary = Boundary::new();
    let root = boundary.to_value(event)?;
    match paths::extract_one(&root, Some(path), None).map_err(crate::errors::plane_err)? {
        Some(value) => Ok(Some(boundary.to_py(py, &value)?)),
        None => Ok(None),
    }
}

fn key_aliases(key_field: &str) -> Vec<&str> {
    match key_field {
        "event_id" => vec!["event_id"],
        "stellar_uuid" => vec!["stellar_uuid", "stellarUuid"],
        "id" => vec!["id"],
        other => vec![other],
    }
}

fn dedup_key<'py>(
    py: Python<'py>,
    event: &Bound<'py, PyAny>,
    key_field: &str,
    custom_jsonpath: Option<&str>,
) -> PyResult<(Option<Bound<'py, PyString>>, Option<String>)> {
    if !event.is_instance_of::<PyDict>() {
        return Ok((None, None));
    }
    if key_field == "custom_jsonpath" {
        let Some(path) = custom_jsonpath.filter(|p| !p.is_empty()) else {
            return Ok((None, None));
        };
        let Ok(raw) = extract_path(py, event, path) else {
            return Ok((None, None));
        };
        return Ok(match normalize_key(py, raw.as_ref())? {
            Some(key) => (Some(key), Some("custom_jsonpath".to_owned())),
            None => (None, None),
        });
    }
    for alias in key_aliases(key_field) {
        let value = mapping_get(event, alias)?;
        if let Some(key) = normalize_key(py, value.as_ref())? {
            return Ok((Some(key), Some(key_field.to_owned())));
        }
    }
    // JSONPath fallback for dotted field names stored as nested paths.
    if key_field.contains('.') || key_field.starts_with('$') {
        let path = if key_field.starts_with('$') {
            key_field.to_owned()
        } else {
            format!("$.{key_field}")
        };
        let resolved =
            extract_path(py, event, &path).and_then(|raw| normalize_key(py, raw.as_ref()));
        return Ok(match resolved {
            Ok(Some(key)) => (Some(key), Some(key_field.to_owned())),
            _ => (None, None),
        });
    }
    Ok((None, None))
}

/// `extract_dedup_key(event, config)` for every event: `(key, key_source)` or `(None, None)`.
///
/// `key_field` must already be stripped (configuration is resolved in Python).
#[pyfunction]
#[pyo3(signature = (events, key_field, custom_jsonpath=None))]
pub fn extract_dedup_keys<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
    key_field: &str,
    custom_jsonpath: Option<&str>,
) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for event in events.try_iter()? {
        let (key, source) = dedup_key(py, &event?, key_field, custom_jsonpath)?;
        out.append((key, source))?;
    }
    Ok(out)
}

/// Carry transport locators and stream-dedup metadata from raw events to the
/// transformed events at the same index (only keys the transformed event lacks).
/// Batches of different lengths are left untouched.
#[pyfunction]
pub fn copy_transport_metadata(
    raw_events: &Bound<'_, PyAny>,
    transformed: &Bound<'_, PyAny>,
) -> PyResult<()> {
    let count = raw_events.len()?;
    if count != transformed.len()? {
        return Ok(());
    }
    for idx in 0..count {
        let enriched = transformed.get_item(idx)?;
        let raw = raw_events.get_item(idx)?;
        if !raw.is_instance_of::<PyDict>() || !enriched.is_instance_of::<PyDict>() {
            continue;
        }
        for key in TRANSPORT_META_KEYS {
            if raw.contains(*key)? && !enriched.contains(*key)? {
                enriched.set_item(*key, raw.get_item(*key)?)?;
            }
        }
    }
    Ok(())
}

/// `[dict(ev) if isinstance(ev, dict) else ev for ev in events]` (one shallow copy per event).
#[pyfunction]
pub fn shallow_copy_events<'py>(
    py: Python<'py>,
    events: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyList>> {
    let dict_type = py.get_type::<PyDict>();
    let out = PyList::empty(py);
    for event in events.try_iter()? {
        let event = event?;
        if event.is_exact_instance_of::<PyDict>() {
            out.append(event.cast::<PyDict>()?.copy()?)?;
        } else if event.is_instance_of::<PyDict>() {
            out.append(dict_type.call1((event,))?)?;
        } else {
            out.append(event)?;
        }
    }
    Ok(out)
}
