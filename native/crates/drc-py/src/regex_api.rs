//! Direct access to the data plane's Python-compatible regex engine
//! (`drc-regex`), used by the control plane's parity tests.

use drc_regex::{Flags, PyRegex, RegexError};
use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;

/// Group spans in character offsets: group 0 and every capture group.
type CharSpans = Vec<Option<(usize, usize)>>;

/// `re.compile(pattern, flags).search(text, pos)` evaluated by the data plane:
/// the `match.span(g)` of group 0 and of every capture group (`None` for a
/// group that did not participate), or `None` when there is no match. `pos` and
/// the spans are character offsets. Raises
/// `ValueError` for an invalid pattern and `RuntimeError` when evaluation hits
/// the backtracking limit.
#[pyfunction]
#[pyo3(signature = (pattern, text, ignore_case=false, multiline=false, dot_all=false, verbose=false, pos=0))]
pub fn regex_search(
    pattern: &str,
    text: &str,
    ignore_case: bool,
    multiline: bool,
    dot_all: bool,
    verbose: bool,
    pos: usize,
) -> PyResult<Option<CharSpans>> {
    let flags = Flags {
        ignore_case,
        multiline,
        dot_all,
        verbose,
    };
    let regex = PyRegex::compile(pattern, flags).map_err(to_py_err)?;
    let start = text.char_indices().nth(pos).map_or(text.len(), |(i, _)| i);
    let Some(spans) = regex.captures_at(text, start).map_err(to_py_err)? else {
        return Ok(None);
    };
    let to_char = |byte: usize| text[..byte].chars().count();
    Ok(Some(
        spans
            .into_iter()
            .map(|span| span.map(|(start, end)| (to_char(start), to_char(end))))
            .collect(),
    ))
}

fn to_py_err(err: RegexError) -> PyErr {
    match err {
        RegexError::Invalid(msg) => PyValueError::new_err(msg),
        RegexError::Limit => PyRuntimeError::new_err(err.to_string()),
    }
}
