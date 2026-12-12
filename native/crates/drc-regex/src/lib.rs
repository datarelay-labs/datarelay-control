//! Python `re` compatible regular expressions for the Data Relay Control data plane.
//!
//! Operators author patterns with Python `re` syntax (the product exposed Python
//! semantics before the data plane moved to Rust). Patterns are translated into
//! the dialect accepted by [`fancy_regex`] (backtracking, look-around and
//! back-references) and evaluated with leftmost-first semantics, which is the
//! same match selection Python uses.
//!
//! Translation covers the syntax differences that change behavior:
//!
//! * `$` without MULTILINE also matches before a final newline (`\n?\z`).
//! * `\Z` is end-of-text (`\z` in Rust).
//! * `(?P=name)` named back-references become `\k<name>`.
//! * `{,n}` becomes `{0,n}`.
//! * `(?#comment)` groups are removed.
//! * Inside character classes `[`, `&&`, `--`, `~~` are literal, `\b` is backspace.
//! * `\<` and `\>` are literal angle brackets (Rust treats them as word boundaries).
//!
//! Pathological patterns cannot hang the runtime: evaluation stops at a
//! backtracking limit and reports [`RegexError::Limit`].

#![forbid(unsafe_code)]

use fancy_regex::{Regex, RegexBuilder};
use thiserror::Error;

/// Backtracking budget per search. Python has no limit; the data plane must not hang.
pub const BACKTRACK_LIMIT: usize = 1_000_000;

/// Byte spans of group 0 and every capture group (`None` when a group did not participate).
pub type GroupSpans = Vec<Option<(usize, usize)>>;

#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum RegexError {
    /// The pattern is not valid Python `re` syntax supported by the data plane.
    #[error("{0}")]
    Invalid(String),
    /// Evaluation exceeded the backtracking limit.
    #[error("regex evaluation exceeded the backtracking limit")]
    Limit,
}

/// Compilation options (the subset of Python `re` flags used by the product).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Flags {
    pub ignore_case: bool,
    pub multiline: bool,
    pub dot_all: bool,
    pub verbose: bool,
}

/// A compiled Python-compatible regular expression.
#[derive(Debug, Clone)]
pub struct PyRegex {
    source: String,
    regex: Regex,
    groups: usize,
}

/// Result of a successful search.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Match {
    /// Group 0 followed by every capture group (`None` when the group did not participate).
    pub groups: Vec<Option<String>>,
    /// Named groups with their group index.
    pub names: Vec<(String, usize)>,
}

impl Match {
    /// Python `match.group(index)`.
    #[must_use]
    pub fn group(&self, index: usize) -> Option<&str> {
        self.groups.get(index).and_then(|g| g.as_deref())
    }

    /// Python `match.group(name)`.
    #[must_use]
    pub fn named(&self, name: &str) -> Option<&str> {
        self.names
            .iter()
            .find(|(n, _)| n == name)
            .and_then(|(_, i)| self.group(*i))
    }

    /// Python `len(match.groups())`.
    #[must_use]
    pub fn group_count(&self) -> usize {
        self.groups.len().saturating_sub(1)
    }
}

impl PyRegex {
    /// Compile a Python `re` pattern.
    pub fn compile(pattern: &str, flags: Flags) -> Result<Self, RegexError> {
        let (inline, multiline) = leading_flags(pattern, flags)?;
        let translated = translate(pattern, multiline)?;
        let mut prefix = String::new();
        if flags.ignore_case {
            prefix.push_str("(?i)");
        }
        if flags.multiline {
            prefix.push_str("(?m)");
        }
        if flags.dot_all {
            prefix.push_str("(?s)");
        }
        if flags.verbose {
            prefix.push_str("(?x)");
        }
        let _ = inline;
        let full = format!("{prefix}{translated}");
        let regex = RegexBuilder::new(&full)
            .backtrack_limit(BACKTRACK_LIMIT)
            .build()
            .map_err(|e| RegexError::Invalid(e.to_string()))?;
        let groups = regex.captures_len().saturating_sub(1);
        Ok(Self {
            source: pattern.to_owned(),
            regex,
            groups,
        })
    }

    /// The original (Python syntax) pattern.
    #[must_use]
    pub fn source(&self) -> &str {
        &self.source
    }

    /// Number of capture groups (`re.Pattern.groups`).
    #[must_use]
    pub fn group_count(&self) -> usize {
        self.groups
    }

    /// Named groups with their group index (`re.Pattern.groupindex`).
    #[must_use]
    pub fn group_names(&self) -> Vec<(String, usize)> {
        self.regex
            .capture_names()
            .enumerate()
            .filter_map(|(i, n)| n.map(|n| (n.to_owned(), i)))
            .collect()
    }

    /// Python `pattern.search(text) is not None`.
    pub fn is_match(&self, text: &str) -> Result<bool, RegexError> {
        self.regex.is_match(text).map_err(runtime_err)
    }

    /// Python `pattern.search(text)`.
    pub fn search(&self, text: &str) -> Result<Option<Match>, RegexError> {
        let Some(caps) = self.regex.captures(text).map_err(runtime_err)? else {
            return Ok(None);
        };
        let groups = (0..caps.len())
            .map(|i| caps.get(i).map(|m| m.as_str().to_owned()))
            .collect();
        let names = self
            .regex
            .capture_names()
            .enumerate()
            .filter_map(|(i, n)| n.map(|n| (n.to_owned(), i)))
            .collect();
        Ok(Some(Match { groups, names }))
    }

    /// Python `pattern.fullmatch(text) is not None`.
    pub fn is_full_match(&self, text: &str) -> Result<bool, RegexError> {
        let Some(caps) = self.regex.captures(text).map_err(runtime_err)? else {
            return Ok(false);
        };
        if caps
            .get(0)
            .is_some_and(|m| m.start() == 0 && m.end() == text.len())
        {
            return Ok(true);
        }
        // Leftmost-first may pick a shorter alternative; anchor explicitly.
        let anchored = Regex::new(&format!(r"\A(?:{})\z", self.regex.as_str()))
            .map_err(|e| RegexError::Invalid(e.to_string()))?;
        anchored.is_match(text).map_err(runtime_err)
    }

    /// Python `pattern.search(text, pos)`: byte spans of group 0 and every capture
    /// group (`None` when a group did not participate) of the first match starting
    /// at or after byte offset `pos`. Text before `pos` is still visible to
    /// look-behind assertions and `^` does not match at `pos` unless it is a line start.
    pub fn captures_at(&self, text: &str, pos: usize) -> Result<Option<GroupSpans>, RegexError> {
        let Some(caps) = self
            .regex
            .captures_from_pos(text, pos)
            .map_err(runtime_err)?
        else {
            return Ok(None);
        };
        Ok(Some(
            (0..caps.len())
                .map(|i| caps.get(i).map(|m| (m.start(), m.end())))
                .collect(),
        ))
    }

    /// Python `pattern.findall(text)` for patterns without groups (whole matches).
    pub fn find_all(&self, text: &str) -> Result<Vec<String>, RegexError> {
        let mut out = Vec::new();
        for m in self.regex.find_iter(text) {
            out.push(m.map_err(runtime_err)?.as_str().to_owned());
        }
        Ok(out)
    }
}

fn runtime_err(err: fancy_regex::Error) -> RegexError {
    match err {
        fancy_regex::Error::RuntimeError(_) => RegexError::Limit,
        other => RegexError::Invalid(other.to_string()),
    }
}

/// Validate leading inline global flags (`(?imsx)`) and report MULTILINE.
fn leading_flags(pattern: &str, flags: Flags) -> Result<(String, bool), RegexError> {
    let mut multiline = flags.multiline;
    let mut rest = pattern;
    let mut seen = String::new();
    while let Some(body) = rest.strip_prefix("(?") {
        let end = body.find(')').unwrap_or(0);
        let spec = &body[..end];
        if end == 0 || !spec.chars().all(|c| "aiLmsux".contains(c)) {
            break;
        }
        if spec.contains('L') {
            return Err(RegexError::Invalid(
                "cannot use LOCALE flag with a str pattern".into(),
            ));
        }
        if spec.contains('m') {
            multiline = true;
        }
        seen.push_str(spec);
        rest = &body[end + 1..];
    }
    Ok((seen, multiline))
}

/// Translate Python `re` syntax into the `fancy_regex` dialect.
fn translate(pattern: &str, multiline: bool) -> Result<String, RegexError> {
    let chars: Vec<char> = pattern.chars().collect();
    let mut out = String::with_capacity(pattern.len() + 8);
    let mut i = 0;
    let mut in_class = false;
    let mut class_start = false;
    let mut prev_class_char: Option<char> = None;
    while i < chars.len() {
        let c = chars[i];
        if in_class {
            match c {
                '\\' => {
                    let Some(&n) = chars.get(i + 1) else {
                        return Err(RegexError::Invalid("bad escape (end of pattern)".into()));
                    };
                    match n {
                        'b' => out.push_str(r"\x08"),
                        '<' | '>' => out.push(n),
                        _ => {
                            out.push('\\');
                            out.push(n);
                        }
                    }
                    prev_class_char = Some('\\');
                    i += 2;
                    class_start = false;
                    continue;
                }
                ']' if !class_start => {
                    in_class = false;
                    out.push(']');
                }
                '[' => out.push_str(r"\["),
                '&' | '~' if prev_class_char == Some(c) => {
                    out.push('\\');
                    out.push(c);
                }
                '-' if prev_class_char == Some('-') => out.push_str(r"\-"),
                _ => out.push(c),
            }
            prev_class_char = Some(c);
            class_start = false;
            i += 1;
            continue;
        }
        match c {
            '\\' => {
                let Some(&n) = chars.get(i + 1) else {
                    return Err(RegexError::Invalid("bad escape (end of pattern)".into()));
                };
                match n {
                    'Z' => out.push_str(r"\z"),
                    '<' | '>' => out.push(n),
                    _ => {
                        out.push('\\');
                        out.push(n);
                    }
                }
                i += 2;
                continue;
            }
            '[' => {
                in_class = true;
                class_start = true;
                prev_class_char = None;
                out.push('[');
                i += 1;
                if chars.get(i) == Some(&'^') {
                    out.push('^');
                    i += 1;
                }
                continue;
            }
            '$' if !multiline => out.push_str(r"(?:\z|(?=\n\z))"),
            '(' if chars.get(i + 1) == Some(&'?') => {
                // (?#comment)
                if chars.get(i + 2) == Some(&'#') {
                    let mut j = i + 3;
                    while j < chars.len() && chars[j] != ')' {
                        j += 1;
                    }
                    i = j + 1;
                    continue;
                }
                // (?P=name) -> \k<name>
                if chars.get(i + 2) == Some(&'P') && chars.get(i + 3) == Some(&'=') {
                    let mut j = i + 4;
                    let mut name = String::new();
                    while j < chars.len() && chars[j] != ')' {
                        name.push(chars[j]);
                        j += 1;
                    }
                    out.push_str(&format!(r"\k<{name}>"));
                    i = j + 1;
                    continue;
                }
                // Global inline flags: drop Python-only `a`/`u`.
                let mut j = i + 2;
                let mut spec = String::new();
                while j < chars.len() && "aiLmsux".contains(chars[j]) {
                    spec.push(chars[j]);
                    j += 1;
                }
                if !spec.is_empty() && chars.get(j) == Some(&')') {
                    let kept: String = spec.chars().filter(|c| "imsx".contains(*c)).collect();
                    if !kept.is_empty() {
                        out.push_str(&format!("(?{kept})"));
                    }
                    i = j + 1;
                    continue;
                }
                out.push('(');
            }
            '{' => {
                // {,n} -> {0,n}
                if chars.get(i + 1) == Some(&',') {
                    let mut j = i + 2;
                    while j < chars.len() && chars[j].is_ascii_digit() {
                        j += 1;
                    }
                    if j > i + 2 && chars.get(j) == Some(&'}') {
                        out.push_str("{0");
                        i += 1;
                        continue;
                    }
                }
                // Python treats a `{` that does not start a valid quantifier as a literal.
                if !starts_quantifier(&chars[i..]) {
                    out.push_str(r"\{");
                    i += 1;
                    continue;
                }
                out.push('{');
            }
            '}' => {
                if quantifier_open(&out) {
                    out.push('}');
                } else {
                    out.push_str(r"\}");
                }
            }
            _ => out.push(c),
        }
        i += 1;
    }
    if in_class {
        return Err(RegexError::Invalid("unterminated character set".into()));
    }
    Ok(out)
}

fn starts_quantifier(rest: &[char]) -> bool {
    // `{m}`, `{m,}`, `{m,n}`, `{,n}`
    let mut j = 1;
    let mut digits = 0;
    while j < rest.len() && rest[j].is_ascii_digit() {
        j += 1;
        digits += 1;
    }
    if rest.get(j) == Some(&'}') {
        return digits > 0;
    }
    if rest.get(j) != Some(&',') {
        return false;
    }
    j += 1;
    let mut digits2 = 0;
    while j < rest.len() && rest[j].is_ascii_digit() {
        j += 1;
        digits2 += 1;
    }
    rest.get(j) == Some(&'}') && (digits > 0 || digits2 > 0)
}

fn quantifier_open(out: &str) -> bool {
    // True when the last unescaped `{` emitted is a quantifier still open.
    let bytes = out.as_bytes();
    let mut k = bytes.len();
    while k > 0 {
        k -= 1;
        match bytes[k] {
            b'{' => return k == 0 || bytes[k - 1] != b'\\',
            b'0'..=b'9' | b',' => {}
            _ => return false,
        }
    }
    false
}

#[cfg(test)]
mod tests {
    use super::*;

    fn search(p: &str, t: &str) -> Option<Vec<Option<String>>> {
        PyRegex::compile(p, Flags::default())
            .unwrap()
            .search(t)
            .unwrap()
            .map(|m| m.groups)
    }

    #[test]
    fn dollar_matches_before_final_newline_like_python() {
        assert!(search(r"abc$", "abc\n").is_some());
        assert!(search(r"abc$", "abc\nx").is_none());
        assert!(search(r"abc\Z", "abc\n").is_none());
        assert!(search(r"abc\Z", "abc").is_some());
    }

    #[test]
    fn named_groups_and_backrefs() {
        let r = PyRegex::compile(r"(?P<w>\w+) (?P=w)", Flags::default()).unwrap();
        let m = r.search("say hello hello").unwrap().unwrap();
        assert_eq!(m.named("w"), Some("hello"));
        assert_eq!(m.group_count(), 1);
    }

    #[test]
    fn grouped_card_backreference() {
        let r =
            PyRegex::compile(r"^\d{4}([ -])\d{4,6}(?:\1\d{4,6}){1,3}$", Flags::default()).unwrap();
        assert!(r.is_match("4111 1111 1111 1111").unwrap());
        assert!(!r.is_match("4111 1111-1111 1111").unwrap());
    }

    #[test]
    fn literal_braces_and_open_quantifier() {
        assert!(search(r"a{,2}b", "aab").is_some());
        assert!(search(r"\{\{x\}\}", "{{x}}").is_some());
        assert!(search(r"{x}", "{x}").is_some());
        assert!(search(r"a{2}", "aa").is_some());
    }

    #[test]
    fn class_literals() {
        assert!(search(r"[[]", "[").is_some());
        assert!(search(r"[a&&b]", "&").is_some());
        assert!(search(r"[]a]", "]").is_some());
        assert!(search(r"\<tag\>", "<tag>").is_some());
    }

    #[test]
    fn ignore_case_flag_and_inline() {
        let r = PyRegex::compile(
            "secret",
            Flags {
                ignore_case: true,
                ..Flags::default()
            },
        )
        .unwrap();
        assert!(r.is_match("A SECRET value").unwrap());
        assert!(search("(?i)secret", "SeCrEt").is_some());
        assert!(search("(?#note)abc", "abc").is_some());
    }

    #[test]
    fn invalid_pattern_is_error() {
        assert!(matches!(
            PyRegex::compile("(unclosed", Flags::default()),
            Err(RegexError::Invalid(_))
        ));
        assert!(matches!(
            PyRegex::compile("[abc", Flags::default()),
            Err(RegexError::Invalid(_))
        ));
    }

    #[test]
    fn catastrophic_backtracking_is_bounded() {
        let r = PyRegex::compile(r"^(a+)+(b)\1$", Flags::default()).unwrap();
        let text = format!("{}c", "a".repeat(40));
        assert!(matches!(r.search(&text), Err(RegexError::Limit) | Ok(None)));
    }

    #[test]
    fn full_match_prefers_whole_string() {
        let r = PyRegex::compile(r"a|ab", Flags::default()).unwrap();
        assert!(r.is_full_match("ab").unwrap());
        assert!(!r.is_full_match("abc").unwrap());
    }
}
