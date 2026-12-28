//! Regular expressions with Python `re` semantics (via `drc-regex`).

use std::sync::Arc;

use drc_regex::{Flags, PyRegex, RegexError};

use crate::error::{JErr, JResult};

/// A compiled JSONata regex literal (`re.compile(pattern, flags)`).
#[derive(Debug)]
pub(crate) struct JRegex {
    re: PyRegex,
    ignore_case: bool,
    multiline: bool,
}

/// One match: byte spans of group 0 and of each capture group.
pub(crate) type Spans = Vec<Option<(usize, usize)>>;

pub(crate) fn regex_err(err: RegexError) -> JErr {
    match err {
        RegexError::Invalid(msg) => JErr::py("error", msg),
        RegexError::Limit => JErr::py(
            "RegexError",
            "regex evaluation exceeded the backtracking limit",
        ),
    }
}

impl JRegex {
    pub fn compile(pattern: &str, ignore_case: bool, multiline: bool) -> JResult<Self> {
        let flags = Flags {
            ignore_case,
            multiline,
            dot_all: false,
            verbose: false,
        };
        let re = PyRegex::compile(pattern, flags).map_err(regex_err)?;
        Ok(Self {
            re,
            ignore_case,
            multiline,
        })
    }

    pub fn source(&self) -> &str {
        self.re.source()
    }

    pub fn ignore_case(&self) -> bool {
        self.ignore_case
    }

    pub fn multiline(&self) -> bool {
        self.multiline
    }

    pub fn group_count(&self) -> usize {
        self.re.group_count()
    }

    /// `pattern.search(text, pos)`.
    pub fn search_at(&self, text: &str, pos: usize) -> JResult<Option<Spans>> {
        self.re.captures_at(text, pos).map_err(regex_err)
    }

    /// Successive matches with `finditer` semantics.
    pub fn find_iter(&self, text: &str) -> JResult<Vec<Spans>> {
        let mut out = Vec::new();
        let mut pos = 0usize;
        let mut must_advance = false;
        while pos <= text.len() {
            let Some(mut spans) = self.search_at(text, pos)? else {
                break;
            };
            let (mut s, mut e) = spans[0].unwrap_or((pos, pos));
            if must_advance && s == pos && e == pos {
                // An empty match may not repeat at the end of the previous empty match.
                let Some(next) = next_char_boundary(text, pos) else {
                    break;
                };
                let Some(again) = self.search_at(text, next)? else {
                    break;
                };
                spans = again;
                (s, e) = spans[0].unwrap_or((next, next));
            }
            must_advance = s == e;
            pos = e;
            out.push(spans);
            let _ = s;
        }
        Ok(out)
    }
}

pub(crate) fn next_char_boundary(text: &str, pos: usize) -> Option<usize> {
    let ch = text[pos..].chars().next()?;
    Some(pos + ch.len_utf8())
}

/// Number of characters before byte offset `byte` (Python string index).
pub(crate) fn char_index(text: &str, byte: usize) -> usize {
    text[..byte].chars().count()
}

/// Iterator state of the `next` closure returned by applying a regex.
pub(crate) struct RegexIter {
    pub text: Arc<str>,
    pub matches: Vec<Spans>,
    pub index: usize,
}

impl JRegex {
    /// Index of a named group (`pattern.groupindex[name]`).
    pub fn group_index(&self, name: &str) -> Option<usize> {
        self.re
            .group_names()
            .into_iter()
            .find(|(n, _)| n == name)
            .map(|(_, i)| i)
    }
}
