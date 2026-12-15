//! `json.dumps` / `json.loads` replacements that work directly on Python objects.
//!
//! The encoder follows CPython's C accelerator (`Modules/_json.c`) step by step:
//! type dispatch order, key coercion, `sort_keys`, `allow_nan`, `default=`,
//! circular-reference detection, nesting limit and every error message. The
//! decoder drives the shared [`drc_core::json`] scanner (a port of the C
//! scanner) and builds Python objects directly. Output is byte-identical to the
//! standard library for every option combination used by the platform.

use std::collections::HashSet;

use drc_core::json::{self as cjson, Builder, Input, PY_JSON_MAX_DEPTH, ParseError, StrRef};
use drc_core::pyfloat;
use pyo3::exceptions::{PyRecursionError, PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{
    PyBool, PyByteArray, PyBytes, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple, PyType,
};

static JSON_DECODE_ERROR: PyOnceLock<Py<PyType>> = PyOnceLock::new();
static DETECT_ENCODING: PyOnceLock<Py<PyAny>> = PyOnceLock::new();
static INT_REPR: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

const ENCODE_DEPTH_MSG: &str = "maximum recursion depth exceeded while encoding a JSON object";

/// Options of one `json.dumps` call.
#[derive(Clone)]
pub struct DumpsOptions<'py> {
    pub ensure_ascii: bool,
    pub item_separator: String,
    pub key_separator: String,
    pub sort_keys: bool,
    pub allow_nan: bool,
    /// `default=` callable; `None` means `JSONEncoder.default` (raises `TypeError`).
    pub default: Option<Bound<'py, PyAny>>,
}

impl DumpsOptions<'_> {
    /// `json.dumps(obj, separators=(",", ":"))`.
    #[must_use]
    pub fn compact() -> Self {
        Self {
            ensure_ascii: true,
            item_separator: ",".to_owned(),
            key_separator: ":".to_owned(),
            sort_keys: false,
            allow_nan: true,
            default: None,
        }
    }

    /// `json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)` (httpx / RFC 5424 body).
    #[must_use]
    pub fn strict_unicode_compact() -> Self {
        Self {
            ensure_ascii: false,
            allow_nan: false,
            ..Self::compact()
        }
    }
}

/// Encoded JSON text as generalized UTF-8 (may hold surrogates when `ensure_ascii=False`).
pub struct Encoded {
    pub bytes: Vec<u8>,
    pub surrogates: bool,
}

impl Encoded {
    /// The Python `str` that `json.dumps` would have returned.
    pub fn to_pystr<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyString>> {
        wtf8_to_pystr(py, &self.bytes, self.surrogates)
    }

    /// `json.dumps(...).encode("utf-8")`, including its `UnicodeEncodeError` for lone surrogates.
    pub fn to_utf8_bytes<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyBytes>> {
        if self.surrogates {
            let text = self.to_pystr(py)?;
            return Ok(text
                .call_method1("encode", ("utf-8",))?
                .cast_into::<PyBytes>()?);
        }
        Ok(PyBytes::new(py, &self.bytes))
    }
}

/// Build a Python `str` from generalized UTF-8.
pub fn wtf8_to_pystr<'py>(
    py: Python<'py>,
    bytes: &[u8],
    surrogates: bool,
) -> PyResult<Bound<'py, PyString>> {
    if surrogates {
        let raw = PyBytes::new(py, bytes);
        return PyString::from_encoded_object(&raw, Some(c"utf-8"), Some(c"surrogatepass"));
    }
    PyString::from_bytes(py, bytes)
}

/// The text of a Python `str` (or subclass) as generalized UTF-8.
///
/// Returns `(bytes, has_surrogates)`; ordinary strings are borrowed.
pub fn str_data<'a>(
    s: &'a Bound<'_, PyString>,
    scratch: &'a mut Vec<u8>,
) -> PyResult<(&'a [u8], bool)> {
    if let Ok(text) = s.to_str() {
        return Ok((text.as_bytes(), false));
    }
    let raw = s.call_method1("encode", ("utf-8", "surrogatepass"))?;
    let raw = raw.cast::<PyBytes>()?;
    scratch.clear();
    scratch.extend_from_slice(raw.as_bytes());
    Ok((scratch.as_slice(), true))
}

/// CPython `Py_TYPE(obj)->tp_name` as used in `json` error messages.
pub fn tp_name(obj: &Bound<'_, PyAny>) -> PyResult<String> {
    let ty = obj.get_type();
    let name = ty.name()?.to_string();
    let flags: u64 = ty
        .getattr(pyo3::intern!(obj.py(), "__flags__"))?
        .extract()?;
    let is_heap = flags & (1 << 9) != 0; // Py_TPFLAGS_HEAPTYPE
    let module = ty
        .module()
        .ok()
        .and_then(|m| m.to_str().ok().map(str::to_owned));
    match module {
        // Static (C) types carry their dotted module path in `tp_name`, except builtins.
        Some(module) if !is_heap && module != "builtins" => Ok(format!("{module}.{name}")),
        _ => Ok(name),
    }
}

fn class_name(obj: &Bound<'_, PyAny>) -> PyResult<String> {
    Ok(obj
        .getattr(pyo3::intern!(obj.py(), "__class__"))?
        .getattr(pyo3::intern!(obj.py(), "__name__"))?
        .str()?
        .to_string())
}

fn push_int(out: &mut Vec<u8>, obj: &Bound<'_, PyAny>) -> PyResult<()> {
    if obj.is_exact_instance_of::<PyInt>() {
        if let Ok(v) = obj.extract::<i64>() {
            out.extend_from_slice(v.to_string().as_bytes());
            return Ok(());
        }
    }
    // `PyLong_Type.tp_repr(obj)`: int subclasses (IntEnum, ...) encode as plain integers.
    let py = obj.py();
    let int_repr = INT_REPR.get_or_try_init(py, || -> PyResult<Py<PyAny>> {
        Ok(py.get_type::<PyInt>().getattr("__repr__")?.unbind())
    })?;
    let text = int_repr.bind(py).call1((obj,))?;
    let text = text.cast::<PyString>()?;
    out.extend_from_slice(text.to_str()?.as_bytes());
    Ok(())
}

enum Frame<'py> {
    Seq {
        seq: Bound<'py, PyAny>,
        len: usize,
        next: usize,
        marker: usize,
        tuple: bool,
    },
    Map {
        items: Vec<(Bound<'py, PyAny>, Bound<'py, PyAny>)>,
        next: usize,
        marker: usize,
    },
    Default {
        marker: usize,
    },
}

/// Iterative port of CPython's `encoder_listencode_obj`.
pub struct Encoder<'a, 'py> {
    opts: &'a DumpsOptions<'py>,
    out: Vec<u8>,
    surrogates: bool,
    markers: HashSet<usize>,
    stack: Vec<Frame<'py>>,
    scratch: Vec<u8>,
}

impl<'a, 'py> Encoder<'a, 'py> {
    #[must_use]
    pub fn new(opts: &'a DumpsOptions<'py>) -> Self {
        Self {
            opts,
            out: Vec::new(),
            surrogates: false,
            markers: HashSet::new(),
            stack: Vec::new(),
            scratch: Vec::new(),
        }
    }

    /// Encode one object; the encoder can be reused for the next one.
    pub fn encode(&mut self, obj: &Bound<'py, PyAny>) -> PyResult<Encoded> {
        self.out.clear();
        self.surrogates = false;
        self.markers.clear();
        self.stack.clear();
        let result = self.run(obj);
        self.stack.clear();
        result?;
        Ok(Encoded {
            bytes: std::mem::take(&mut self.out),
            surrogates: self.surrogates,
        })
    }

    fn run(&mut self, obj: &Bound<'py, PyAny>) -> PyResult<()> {
        self.emit(obj)?;
        while let Some(top) = self.stack.last_mut() {
            match top {
                Frame::Seq {
                    seq,
                    len,
                    next,
                    marker,
                    tuple,
                } => {
                    // Lists are re-measured on every step, like `PySequence_Fast_GET_SIZE`.
                    let size = if *tuple {
                        *len
                    } else {
                        seq.cast::<PyList>()?.len()
                    };
                    if *next < size {
                        let child = if *tuple {
                            seq.cast::<PyTuple>()?.get_item(*next)?
                        } else {
                            seq.cast::<PyList>()?.get_item(*next)?
                        };
                        if *next > 0 {
                            self.out
                                .extend_from_slice(self.opts.item_separator.as_bytes());
                        }
                        *next += 1;
                        self.emit(&child)?;
                    } else {
                        let marker = *marker;
                        self.stack.pop();
                        self.markers.remove(&marker);
                        self.out.push(b']');
                    }
                }
                Frame::Map {
                    items,
                    next,
                    marker,
                } => {
                    if *next < items.len() {
                        let first = *next == 0;
                        let (key, value) = items[*next].clone();
                        *next += 1;
                        self.emit_key(&key, first)?;
                        self.emit(&value)?;
                    } else {
                        let marker = *marker;
                        self.stack.pop();
                        self.markers.remove(&marker);
                        self.out.push(b'}');
                    }
                }
                Frame::Default { marker } => {
                    let marker = *marker;
                    self.stack.pop();
                    self.markers.remove(&marker);
                }
            }
        }
        Ok(())
    }

    fn enter(&self) -> PyResult<()> {
        if self.stack.len() >= PY_JSON_MAX_DEPTH {
            return Err(PyRecursionError::new_err(ENCODE_DEPTH_MSG));
        }
        Ok(())
    }

    fn mark(&mut self, obj: &Bound<'py, PyAny>) -> PyResult<usize> {
        let id = obj.as_ptr() as usize;
        if !self.markers.insert(id) {
            return Err(PyValueError::new_err("Circular reference detected"));
        }
        Ok(id)
    }

    fn emit_str(&mut self, s: &Bound<'py, PyString>) -> PyResult<()> {
        let mut scratch = std::mem::take(&mut self.scratch);
        let result = str_data(s, &mut scratch).map(|(data, surrogates)| {
            cjson::escape_into(&mut self.out, data, self.opts.ensure_ascii);
            if surrogates && !self.opts.ensure_ascii {
                self.surrogates = true;
            }
        });
        self.scratch = scratch;
        result
    }

    fn float_text(&self, obj: &Bound<'py, PyAny>) -> PyResult<String> {
        let v = obj.extract::<f64>()?;
        if v.is_finite() {
            return Ok(pyfloat::repr_finite(v));
        }
        if !self.opts.allow_nan {
            return Err(PyValueError::new_err(format!(
                "Out of range float values are not JSON compliant: {}",
                obj.repr()?.to_str()?
            )));
        }
        Ok(pyfloat::json_float(v))
    }

    fn emit(&mut self, obj: &Bound<'py, PyAny>) -> PyResult<()> {
        if obj.is_none() {
            self.out.extend_from_slice(b"null");
        } else if obj.is_exact_instance_of::<PyBool>() {
            let text: &[u8] = if obj.is_truthy()? { b"true" } else { b"false" };
            self.out.extend_from_slice(text);
        } else if let Ok(s) = obj.cast::<PyString>() {
            self.emit_str(s)?;
        } else if obj.is_instance_of::<PyInt>() {
            push_int(&mut self.out, obj)?;
        } else if obj.is_instance_of::<PyFloat>() {
            let text = self.float_text(obj)?;
            self.out.extend_from_slice(text.as_bytes());
        } else if obj.is_instance_of::<PyList>() || obj.is_instance_of::<PyTuple>() {
            self.enter()?;
            let tuple = !obj.is_instance_of::<PyList>();
            let len = if tuple {
                obj.cast::<PyTuple>()?.len()
            } else {
                obj.cast::<PyList>()?.len()
            };
            if len == 0 {
                self.out.extend_from_slice(b"[]");
                return Ok(());
            }
            let marker = self.mark(obj)?;
            self.out.push(b'[');
            self.stack.push(Frame::Seq {
                seq: obj.clone(),
                len,
                next: 0,
                marker,
                tuple,
            });
        } else if let Ok(dict) = obj.cast::<PyDict>() {
            self.enter()?;
            if dict.is_empty() {
                self.out.extend_from_slice(b"{}");
                return Ok(());
            }
            let marker = self.mark(obj)?;
            let items = self.dict_items(dict)?;
            self.out.push(b'{');
            self.stack.push(Frame::Map {
                items,
                next: 0,
                marker,
            });
        } else {
            let marker = self.mark(obj)?;
            let replacement = match &self.opts.default {
                Some(default) => default.call1((obj,))?,
                None => {
                    return Err(PyTypeError::new_err(format!(
                        "Object of type {} is not JSON serializable",
                        class_name(obj)?
                    )));
                }
            };
            self.enter()?;
            self.stack.push(Frame::Default { marker });
            self.emit(&replacement)?;
        }
        Ok(())
    }

    fn dict_items(
        &self,
        dict: &Bound<'py, PyDict>,
    ) -> PyResult<Vec<(Bound<'py, PyAny>, Bound<'py, PyAny>)>> {
        let exact = dict.is_exact_instance_of::<PyDict>();
        if exact && !self.opts.sort_keys {
            return Ok(dict.iter().collect());
        }
        // `PyMapping_Items(dct)`, then `PyList_Sort(items)` when sorting.
        let items_obj = if exact {
            dict.items().into_any()
        } else {
            pyo3::types::PyList::new(
                dict.py(),
                dict.call_method0("items")?
                    .try_iter()?
                    .collect::<PyResult<Vec<_>>>()?,
            )?
            .into_any()
        };
        let items_list = items_obj.cast::<PyList>()?;
        if self.opts.sort_keys {
            let all_exact_str = items_list.iter().all(|item| {
                item.cast::<PyTuple>()
                    .ok()
                    .and_then(|t| t.get_item(0).ok())
                    .is_some_and(|k| k.is_exact_instance_of::<PyString>())
            });
            if all_exact_str {
                let mut pairs = Vec::with_capacity(items_list.len());
                let mut scratch = Vec::new();
                for item in items_list.iter() {
                    let t = item.cast::<PyTuple>()?;
                    let key = t.get_item(0)?;
                    let sort_key = str_data(key.cast::<PyString>()?, &mut scratch)?.0.to_vec();
                    pairs.push((sort_key, key, t.get_item(1)?));
                }
                // Generalized UTF-8 byte order equals code point order (Python str comparison).
                pairs.sort_by(|a, b| a.0.cmp(&b.0));
                return Ok(pairs.into_iter().map(|(_, k, v)| (k, v)).collect());
            }
            items_list.sort()?;
        }
        items_list
            .iter()
            .map(|item| {
                let t = item.cast_into::<PyTuple>()?;
                Ok((t.get_item(0)?, t.get_item(1)?))
            })
            .collect()
    }

    fn emit_key(&mut self, key: &Bound<'py, PyAny>, first: bool) -> PyResult<()> {
        // `encoder_encode_key_value`: str, float, True/False/None, int, else TypeError.
        let is_str = key.is_instance_of::<PyString>();
        let text = if is_str {
            String::new()
        } else if key.is_instance_of::<PyFloat>() {
            self.float_text(key)?
        } else if key.is_none() {
            "null".to_owned()
        } else if key.is_exact_instance_of::<PyBool>() {
            if key.is_truthy()? {
                "true".to_owned()
            } else {
                "false".to_owned()
            }
        } else if key.is_instance_of::<PyInt>() {
            let mut buf = Vec::new();
            push_int(&mut buf, key)?;
            String::from_utf8(buf).unwrap_or_default()
        } else {
            return Err(PyTypeError::new_err(format!(
                "keys must be str, int, float, bool or None, not {}",
                tp_name(key)?
            )));
        };
        if !first {
            self.out
                .extend_from_slice(self.opts.item_separator.as_bytes());
        }
        if is_str {
            self.emit_str(key.cast::<PyString>()?)?;
        } else {
            cjson::escape_into(&mut self.out, text.as_bytes(), self.opts.ensure_ascii);
        }
        self.out
            .extend_from_slice(self.opts.key_separator.as_bytes());
        Ok(())
    }
}

/// Encode `obj` exactly as `json.dumps(obj, **opts)`.
pub fn dumps<'py>(obj: &Bound<'py, PyAny>, opts: &DumpsOptions<'py>) -> PyResult<Encoded> {
    Encoder::new(opts).encode(obj)
}

fn parse_options<'py>(
    ensure_ascii: bool,
    separators: Option<(String, String)>,
    sort_keys: bool,
    allow_nan: bool,
    default: Option<Bound<'py, PyAny>>,
) -> DumpsOptions<'py> {
    let (item_separator, key_separator) =
        separators.unwrap_or_else(|| (", ".to_owned(), ": ".to_owned()));
    DumpsOptions {
        ensure_ascii,
        item_separator,
        key_separator,
        sort_keys,
        allow_nan,
        default,
    }
}

/// `json.dumps(obj, ensure_ascii=..., separators=..., sort_keys=..., allow_nan=..., default=...)`.
#[pyfunction]
#[pyo3(signature = (obj, *, ensure_ascii=true, separators=None, sort_keys=false, allow_nan=true, default=None))]
pub fn json_dumps<'py>(
    py: Python<'py>,
    obj: &Bound<'py, PyAny>,
    ensure_ascii: bool,
    separators: Option<(String, String)>,
    sort_keys: bool,
    allow_nan: bool,
    default: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyString>> {
    let opts = parse_options(ensure_ascii, separators, sort_keys, allow_nan, default);
    dumps(obj, &opts)?.to_pystr(py)
}

/// `json.dumps(obj, ...).encode("utf-8")`.
#[pyfunction]
#[pyo3(signature = (obj, *, ensure_ascii=true, separators=None, sort_keys=false, allow_nan=true, default=None))]
pub fn json_dumps_bytes<'py>(
    py: Python<'py>,
    obj: &Bound<'py, PyAny>,
    ensure_ascii: bool,
    separators: Option<(String, String)>,
    sort_keys: bool,
    allow_nan: bool,
    default: Option<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyBytes>> {
    let opts = parse_options(ensure_ascii, separators, sort_keys, allow_nan, default);
    dumps(obj, &opts)?.to_utf8_bytes(py)
}

// ----------------------------------------------------------------------------
// Decoding
// ----------------------------------------------------------------------------

struct PyBuilder<'py> {
    py: Python<'py>,
}

impl<'py> PyBuilder<'py> {
    fn pystr(&self, value: StrRef<'_>) -> PyResult<Bound<'py, PyString>> {
        match value {
            StrRef::Utf8(s) => Ok(PyString::new(self.py, s)),
            StrRef::Wtf8(b) => wtf8_to_pystr(self.py, b, true),
        }
    }
}

impl<'py> Builder for PyBuilder<'py> {
    type Out = Bound<'py, PyAny>;
    type Arr = Bound<'py, PyList>;
    type Obj = Bound<'py, PyDict>;
    type Key = Bound<'py, PyString>;
    type Err = PyErr;

    fn null(&mut self) -> PyResult<Self::Out> {
        Ok(self.py.None().into_bound(self.py))
    }
    fn boolean(&mut self, value: bool) -> PyResult<Self::Out> {
        Ok(PyBool::new(self.py, value).to_owned().into_any())
    }
    fn int(&mut self, text: &str) -> PyResult<Self::Out> {
        if let Ok(v) = text.parse::<i64>() {
            return Ok(v.into_pyobject(self.py)?.into_any());
        }
        // Arbitrary precision (and the `int_max_str_digits` guard) exactly as `int(text)`.
        self.py.get_type::<PyInt>().call1((text,))
    }
    fn float(&mut self, value: f64) -> PyResult<Self::Out> {
        Ok(PyFloat::new(self.py, value).into_any())
    }
    fn string(&mut self, value: StrRef<'_>) -> PyResult<Self::Out> {
        Ok(self.pystr(value)?.into_any())
    }
    fn key(&mut self, value: StrRef<'_>) -> PyResult<Self::Key> {
        self.pystr(value)
    }
    fn array(&mut self) -> PyResult<Self::Arr> {
        Ok(PyList::empty(self.py))
    }
    fn push(&mut self, array: &mut Self::Arr, value: Self::Out) -> PyResult<()> {
        array.append(value)
    }
    fn end_array(&mut self, array: Self::Arr) -> PyResult<Self::Out> {
        Ok(array.into_any())
    }
    fn object(&mut self) -> PyResult<Self::Obj> {
        Ok(PyDict::new(self.py))
    }
    fn insert(&mut self, object: &mut Self::Obj, key: Self::Key, value: Self::Out) -> PyResult<()> {
        object.set_item(key, value)
    }
    fn end_object(&mut self, object: Self::Obj) -> PyResult<Self::Out> {
        Ok(object.into_any())
    }
}

fn decode_error<'py>(py: Python<'py>, msg: &str, doc: &Bound<'py, PyAny>, pos: usize) -> PyErr {
    match JSON_DECODE_ERROR.import(py, "json", "JSONDecodeError") {
        Ok(cls) => match cls.call1((msg, doc, pos)) {
            Ok(exc) => PyErr::from_value(exc),
            Err(err) => err,
        },
        Err(err) => err,
    }
}

/// Parse decoded text; `doc` builds the Python `str` reported in `JSONDecodeError`.
fn parse_text<'py>(
    py: Python<'py>,
    input: Input<'_>,
    doc: impl FnOnce() -> PyResult<Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let mut builder = PyBuilder { py };
    match cjson::parse_with(input, PY_JSON_MAX_DEPTH, &mut builder) {
        Ok(value) => Ok(value),
        Err(ParseError::Build(err)) => Err(err),
        Err(ParseError::Depth { object }) => Err(PyRecursionError::new_err(format!(
            "maximum recursion depth exceeded while decoding a JSON {} from a unicode string",
            if object { "object" } else { "array" }
        ))),
        Err(ParseError::Syntax { msg, at }) => {
            let pos = cjson::char_offset(input.bytes(), at);
            Err(decode_error(py, msg, &doc()?, pos))
        }
    }
}

fn loads_str<'py>(
    py: Python<'py>,
    s: &Bound<'py, PyString>,
    check_bom: bool,
) -> PyResult<Bound<'py, PyAny>> {
    let mut scratch = Vec::new();
    let (data, surrogates) = str_data(s, &mut scratch)?;
    if check_bom && data.starts_with("\u{feff}".as_bytes()) {
        return Err(decode_error(
            py,
            "Unexpected UTF-8 BOM (decode using utf-8-sig)",
            s.as_any(),
            0,
        ));
    }
    let input = if surrogates {
        Input::wtf8(data)
    } else {
        Input::str(std::str::from_utf8(data).unwrap_or_default())
    };
    parse_text(py, input, || Ok(s.clone().into_any()))
}

/// `json.loads(s)` for `str`, `bytes` or `bytearray`.
pub fn loads<'py>(py: Python<'py>, s: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    if let Ok(text) = s.cast::<PyString>() {
        return loads_str(py, text, true);
    }
    let raw: Vec<u8>;
    let bytes: &[u8] = if let Ok(b) = s.cast::<PyBytes>() {
        b.as_bytes()
    } else if let Ok(b) = s.cast::<PyByteArray>() {
        raw = b.to_vec();
        &raw
    } else {
        return Err(PyTypeError::new_err(format!(
            "the JSON object must be str, bytes or bytearray, not {}",
            class_name(s)?
        )));
    };
    // `json.detect_encoding` answers "utf-8" whenever the first two bytes are non-zero and
    // there is no BOM; valid UTF-8 then decodes to the same text without a round trip.
    let utf8_by_detection = !bytes.first().is_some_and(|b| *b == 0)
        && !bytes.get(1).is_some_and(|b| *b == 0)
        && !bytes.starts_with(&[0xEF, 0xBB, 0xBF])
        && !bytes.starts_with(&[0xFF, 0xFE])
        && !bytes.starts_with(&[0xFE, 0xFF]);
    if utf8_by_detection {
        if let Ok(text) = std::str::from_utf8(bytes) {
            return parse_text(py, Input::str(text), || {
                Ok(PyString::new(py, text).into_any())
            });
        }
    }
    let detect = DETECT_ENCODING.import(py, "json", "detect_encoding")?;
    let encoding = detect.call1((s,))?;
    let decoded = s.call_method1("decode", (encoding, "surrogatepass"))?;
    loads_str(py, decoded.cast::<PyString>()?, false)
}

/// `json.loads(s)`.
#[pyfunction]
pub fn json_loads<'py>(py: Python<'py>, s: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    loads(py, s)
}

/// `[json.loads(s) for s in items]` without stopping at the first failure.
///
/// Returns one `(True, value)` or `(False, exception)` tuple per item, in order,
/// so callers keep their per-record error handling.
#[pyfunction]
pub fn json_loads_many<'py>(
    py: Python<'py>,
    items: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyList>> {
    let out = PyList::empty(py);
    for item in items.try_iter()? {
        let item = item?;
        let entry = match loads(py, &item) {
            Ok(value) => PyTuple::new(py, [true.into_pyobject(py)?.to_owned().into_any(), value])?,
            Err(err) => {
                let exc = err.value(py);
                if !exc.is_instance_of::<pyo3::exceptions::PyException>() {
                    return Err(err);
                }
                PyTuple::new(
                    py,
                    [
                        false.into_pyobject(py)?.to_owned().into_any(),
                        exc.clone().into_any(),
                    ],
                )?
            }
        };
        out.append(entry)?;
    }
    Ok(out)
}
