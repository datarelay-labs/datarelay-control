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
//! Patterns that use IGNORECASE (the [`Flags::ignore_case`] flag, `(?i)` or a
//! scoped `(?i:...)`) or the ASCII flag (`(?a)`, `(?a:...)`) go through a
//! separate, Python-exact translator (`exact`): CPython's case-insensitive
//! equality (simple lowercase mapping plus `re._casefix`, uppercase checks for
//! some set ranges, `lower()`-equal back-references) differs from Unicode
//! simple case folding, so every case-insensitive literal and set is expanded
//! into the explicit code points CPython 3.12 (3.12.8 or later, see `exact`)
//! accepts and `fancy_regex`'s own
//! case-insensitive mode is not used. Patterns without either flag keep the
//! translation below unchanged.
//!
//! Pathological patterns cannot hang the runtime: evaluation stops at a
//! backtracking limit and reports [`RegexError::Limit`].

#![forbid(unsafe_code)]

mod exact;
mod pycase;
mod pycase_tables;

use std::sync::Once;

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
        install_backref_matcher();
        let full = if exact::needed(pattern, flags) {
            exact::translate(pattern, flags)?
        } else {
            legacy_translation(pattern, flags)?
        };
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

/// Translation for patterns without IGNORECASE or ASCII (the original path).
fn legacy_translation(pattern: &str, flags: Flags) -> Result<String, RegexError> {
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
    Ok(format!("{prefix}{translated}"))
}

/// Install CPython's `GROUPREF_UNI_IGNORE` comparison for case-insensitive
/// back-references (`(?i:\k<n>)`, emitted only by the exact translator).
fn install_backref_matcher() {
    static INSTALL: Once = Once::new();
    INSTALL.call_once(|| {
        fancy_regex::set_casei_backref_matcher(python_casei_backref);
    });
}

/// Match `reference` at `haystack[ix..]` comparing `lower()` of each character
/// (same number of characters; byte lengths may differ). Returns the end offset.
fn python_casei_backref(haystack: &[u8], ix: usize, reference: &[u8]) -> Option<usize> {
    let reference = std::str::from_utf8(reference).ok()?;
    let mut pos = ix;
    for r in reference.chars() {
        let len = match *haystack.get(pos)? {
            0x00..=0x7F => 1,
            0xC0..=0xDF => 2,
            0xE0..=0xEF => 3,
            0xF0..=0xF7 => 4,
            _ => return None,
        };
        let c = std::str::from_utf8(haystack.get(pos..pos + len)?)
            .ok()?
            .chars()
            .next()?;
        if pycase::lower(u32::from(c)) != pycase::lower(u32::from(r)) {
            return None;
        }
        pos += len;
    }
    Some(pos)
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

    fn ic() -> Flags {
        Flags {
            ignore_case: true,
            ..Flags::default()
        }
    }

    fn found(p: &str, t: &str, flags: Flags) -> bool {
        PyRegex::compile(p, flags).unwrap().is_match(t).unwrap()
    }

    #[test]
    fn ignore_case_follows_python_lower_and_casefix() {
        // Simple lowercase mapping: KELVIN SIGN and İ lowercase to ASCII letters.
        assert!(found("k", "\u{212A}", ic()));
        assert!(found("\u{212A}", "K", ic()));
        assert!(found("i", "\u{130}", ic()));
        assert!(found("\u{130}", "I", ic()));
        // re._casefix extra cases.
        assert!(found("s", "\u{17F}", ic()));
        assert!(found("\u{3C3}", "\u{3C2}", ic()));
        assert!(found("\u{B5}", "\u{39C}", ic()));
        assert!(found("\u{390}", "\u{1FD3}", ic()));
        // sre's uppercase of ß is the first character of its full mapping ("S"),
        // so ß is cased; ẞ lowercases to ß.
        assert!(found("\u{DF}", "\u{1E9E}", ic()));
        assert!(!found("\u{DF}", "s", ic()));
        assert!(!found("x", "X", Flags::default()));
    }

    #[test]
    fn ignore_case_sets_and_ranges() {
        assert!(found("^[a-z]+$", "\u{212A}\u{17F}ABC", ic()));
        assert!(!found("[^a-z]", "\u{212A}\u{17F}ABC", ic()));
        assert!(found("[^a-z]", "1", ic()));
        // RANGE_UNI_IGNORE (range beyond the BMP) also tests upper().
        assert!(found("[\u{E0}-\u{10428}]", "\u{10400}", ic()));
        assert!(found("[\u{E0}-\u{10428}]", "\u{10428}", ic()));
        assert!(!found("[\u{E0}-\u{10428}]", "A", ic()));
        // U+00DF is reached through U+1E9E (in the range), which lowercases to it.
        assert!(found("[\u{E0}-\u{10428}]", "\u{DF}", ic()));
    }

    /// Non-BMP set items follow the corrected `_optimize_charset` of CPython
    /// 3.12.8+ / 3.13.1+ (gh-126505), not the 3.12.3 behaviour in which an
    /// upper-case non-BMP literal in a multi-item set never matched.
    #[test]
    fn ignore_case_non_bmp_set_items_follow_gh_126505() {
        // DESERET CAPITAL LONG I (U+10400) / SMALL LONG I (U+10428).
        for set in [
            "[\u{10400}x]",
            "[\u{10428}x]",
            "[\u{10400}]",
            "[\u{10400}\x00]",
        ] {
            assert!(found(set, "\u{10400}", ic()), "{set}");
            assert!(found(set, "\u{10428}", ic()), "{set}");
            assert!(!found(set, "\u{10401}", ic()), "{set}");
        }
        assert!(found("[\u{10400}\\d]", "\u{10428}", ic()));
        assert!(found("^[^\u{10400}x]$", "\u{10401}", ic()));
        assert!(!found("[^\u{10400}x]", "\u{10428}X\u{10400}", ic()));
        // An uncased non-BMP literal does not make the set case-insensitive.
        assert!(found("[\u{1F600}x]", "\u{1F600}", ic()));
        // ASCII flag: a range past the BMP no longer tests the Unicode
        // uppercase (U+0266 uppercases to U+A7AA) ...
        assert!(!found("(?a)[\u{A7AA}-\u{10000}]", "\u{266}", ic()));
        assert!(found("(?a)[\u{A7AA}-\u{10000}]", "\u{A7AA}", ic()));
        assert!(!found("(?a)[\u{10428}-\u{1044F}]", "\u{10400}", ic()));
        assert!(found("[\u{10428}-\u{1044F}]", "\u{10400}", ic()));
        // ... but still ASCII-lowers the subject.
        assert!(found("(?a)[a-\u{10000}]", "A", ic()));
        assert!(!found("(?a)[\u{E0}-\u{10000}]", "\u{C0}", ic()));
        // A non-BMP literal under ASCII is uncased and matches only itself.
        assert!(found("(?a)[\u{10400}x]", "\u{10400}", ic()));
        assert!(!found("(?a)[\u{10400}x]", "\u{10428}", ic()));
    }

    #[test]
    fn ignore_case_backreferences_compare_lower() {
        assert!(found(r"(.)\1", "k\u{212A}", ic()));
        assert!(found(r"(.)\1", "\u{130}i", ic()));
        assert!(found(r"(?P<c>.)(?P=c)", "kK", ic()));
        // lower('ſ') == 'ſ' and lower('ς') == 'ς': back-references do not use _casefix.
        assert!(!found(r"^(.)\1$", "s\u{17F}", ic()));
        assert!(!found(r"^(.)\1$", "\u{3C3}\u{3C2}", ic()));
        let r = PyRegex::compile(r"(\w+)=\1", ic()).unwrap();
        let m = r.captures_at("x STRASSE=stra\u{17F}se", 0).unwrap();
        assert_eq!(m, None);
        let m = r.captures_at("x Kelvin=\u{212A}ELVIN", 0).unwrap().unwrap();
        assert_eq!(m[0], Some((2, 17)));
        assert_eq!(m[1], Some((2, 8)));
    }

    #[test]
    fn scoped_and_global_inline_ignore_case() {
        assert!(found("(?i:k)K", "\u{212A}K", Flags::default()));
        assert!(!found("(?i:k)K", "\u{212A}k", Flags::default()));
        assert!(!found("(?-i:k)", "K", ic()));
        assert!(found("(?i)a(?-i:b)", "Ab", Flags::default()));
        assert!(!found("(?i)a(?-i:b)", "AB", Flags::default()));
        // Python 3.11+ rejects global flags that are not at the start.
        assert!(PyRegex::compile("a(?i)b", Flags::default()).is_err());
        assert!(PyRegex::compile("(?x) (?i) k", Flags::default()).is_ok());
    }

    #[test]
    fn ascii_flag_is_honoured() {
        assert!(!found("(?a)k", "\u{212A}", ic()));
        assert!(found("(?a)k", "K", ic()));
        assert!(!found(r"(?a)\w", "\u{E9}", Flags::default()));
        assert!(found(r"\w", "\u{E9}", Flags::default()));
        assert!(found(r"(?a)\bx\b", "\u{E9}x\u{E9}", Flags::default()));
        assert!(found(r"(?a)(?u:\w)", "\u{E9}", Flags::default()));
        assert!(PyRegex::compile("(?a)(?u)x", Flags::default()).is_err());
        assert!(PyRegex::compile("(?-a:x)", Flags::default()).is_err());
        // Explicitly unsupported rather than silently different.
        assert!(PyRegex::compile(r"(?a)(.)\1", ic()).is_err());
    }

    #[test]
    fn multiline_dotall_and_verbose_under_ignore_case() {
        let ml = Flags {
            multiline: true,
            ..ic()
        };
        assert!(found("^k.$", "x\n\u{212A}\u{E9}\n", ml));
        assert!(!found("^k.$", "x\n\u{212A}\u{E9}\ny", ic()));
        let dot = Flags {
            dot_all: true,
            ..ic()
        };
        assert!(found("k.", "\u{212A}\n", dot));
        assert!(!found("k.", "\u{212A}\n", ic()));
        let verbose = Flags {
            verbose: true,
            ..ic()
        };
        assert!(found(r" k \  s # comment [", "K \u{17F}", verbose));
        // Whitespace inside a set stays literal in VERBOSE mode.
        assert!(found("[ k]", " ", verbose));
    }

    #[test]
    fn exact_path_is_only_used_with_ignore_case_or_ascii() {
        for p in [
            r"abc",
            r"(?m)^a$",
            r"(?s)a.b",
            r"[(?i)]",
            r"\(?i\)",
            r"(?P<n>x)(?P=n)",
        ] {
            assert!(!exact::needed(p, Flags::default()), "{p}");
            let compiled = PyRegex::compile(p, Flags::default()).unwrap();
            let legacy = legacy_translation(p, Flags::default()).unwrap();
            assert_eq!(compiled.regex.as_str(), legacy, "{p}");
        }
        for p in [r"(?i)abc", r"(?i:a)", r"(?a)\w", r"(?ai)x", r"x(?-i:y)"] {
            assert!(exact::needed(p, Flags::default()), "{p}");
        }
        assert!(exact::needed("abc", ic()));
    }

    #[test]
    fn lookarounds_and_full_match_under_ignore_case() {
        // Expanded sets mix UTF-8 widths (k / KELVIN SIGN) inside a look-behind.
        assert!(found("(?<=k)x", "\u{212A}x", ic()));
        assert!(!found("(?<!k)x", "\u{212A}x", ic()));
        assert!(found("x(?=s)", "x\u{17F}", ic()));
        let r = PyRegex::compile("[a-z]+|k", ic()).unwrap();
        assert!(r.is_full_match("\u{212A}ELVIN").unwrap());
        assert_eq!(
            PyRegex::compile("(?i)stra(ss|\u{DF})e", Flags::default())
                .unwrap()
                .find_all("STRASSE stra\u{1E9E}e")
                .unwrap(),
            ["STRASSE", "stra\u{1E9E}e"]
        );
    }

    #[test]
    fn exact_path_keeps_backtracking_limit() {
        let r = PyRegex::compile(r"^(a+)+(b)\1$", ic()).unwrap();
        let text = format!("{}c", "A".repeat(40));
        assert!(matches!(r.search(&text), Err(RegexError::Limit) | Ok(None)));
    }

    #[test]
    fn exact_path_rejects_python_invalid_patterns() {
        for p in [
            "(a)\\2", "(a\\1)", "[b-a]", "[\\w-z]", "\\q", "a**", "*a", "^*", "\\777", "a{3,2}",
            "(?P=x)", "(?<n>a)", "(a", "a)", "[a", "\\", "(?L)x", "(?i-i:x)",
        ] {
            assert!(PyRegex::compile(p, ic()).is_err(), "{p}");
        }
    }
}
