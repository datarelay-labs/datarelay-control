//! Concrete Protection field path grammar (not a general JSONPath query engine).
//!
//! Protection rules target definite object members, array indexes and the
//! historical schema `[]` wildcard. RFC 9535 quoted member-name escapes are
//! decoded; malformed paths are rejected instead of being treated as the
//! document root. Error messages are operator-visible and kept verbatim.

use drc_core::pystr;

/// One decoded path token.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Seg {
    /// Object member name.
    Key(String),
    /// Historical array wildcard (`[]`, `[*]`, `[:]`, `[::]`).
    Wildcard,
    /// Array index.
    Index(Index),
}

/// An array index with exact Python `int` semantics (arbitrarily large).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Index {
    /// The index when it fits `i64` (larger magnitudes never select an element).
    pub value: Option<i64>,
    /// Decimal text as written in the path (`-?(0|[1-9][0-9]*)`).
    pub text: String,
}

impl Index {
    /// Python `-len(node) <= seg < len(node)`, returning the normalized position.
    #[must_use]
    pub fn resolve(&self, len: usize) -> Option<usize> {
        let value = self.value?;
        let len = i64::try_from(len).ok()?;
        if value >= len || value < -len {
            return None;
        }
        usize::try_from(if value < 0 { len + value } else { value }).ok()
    }
}

/// Error raised for an invalid Protection field path (Python `ValueError`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PathError(pub String);

impl std::fmt::Display for PathError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

fn err<T>(msg: &str) -> Result<T, PathError> {
    Err(PathError(msg.to_owned()))
}

fn normalized(path: &str) -> Vec<char> {
    let text = pystr::strip(path);
    if text.starts_with('$') {
        text.chars().collect()
    } else {
        "$.".chars().chain(text.chars()).collect()
    }
}

fn starts_with(text: &[char], at: usize, lit: &str) -> bool {
    let lit: Vec<char> = lit.chars().collect();
    text.len() >= at + lit.len() && text[at..at + lit.len()] == lit[..]
}

fn unicode_escape(path: &[char], index: usize) -> Result<(u32, usize), PathError> {
    let digits = path
        .get(index + 1..(index + 5).min(path.len()))
        .unwrap_or(&[]);
    if digits.len() != 4 || !digits.iter().all(char::is_ascii_hexdigit) {
        return err("Invalid Unicode escape in Protection field path");
    }
    let text: String = digits.iter().collect();
    let cp = u32::from_str_radix(&text, 16)
        .map_err(|_| PathError("Invalid Unicode escape in Protection field path".into()))?;
    Ok((cp, index + 5))
}

fn read_quoted_key(path: &[char], start: usize) -> Result<(String, usize), PathError> {
    let quote = path[start];
    let mut i = start + 1;
    let mut value = String::new();
    while i < path.len() {
        let c = path[i];
        if c == quote {
            // The internal historical wildcard "[]" must not be confused with a
            // literal member bearing that exact name.
            if value == "[]" {
                return err("Ambiguous literal '[]' member requires a versioned path");
            }
            return Ok((value, i + 1));
        }
        if c != '\\' {
            if u32::from(c) < 32 {
                return err("Unescaped control character in Protection field path");
            }
            value.push(c);
            i += 1;
            continue;
        }
        i += 1;
        if i >= path.len() {
            return err("Unterminated escape in Protection field path");
        }
        let esc = path[i];
        let simple = match esc {
            '\\' => Some('\\'),
            '\'' => Some('\''),
            '"' => Some('"'),
            '/' => Some('/'),
            'b' => Some('\u{8}'),
            'f' => Some('\u{c}'),
            'n' => Some('\n'),
            'r' => Some('\r'),
            't' => Some('\t'),
            _ => None,
        };
        if let Some(ch) = simple {
            value.push(ch);
            i += 1;
            continue;
        }
        if esc != 'u' {
            return err("Unsupported escape in Protection field path");
        }
        let (mut cp, next) = unicode_escape(path, i)?;
        i = next;
        if (0xD800..=0xDBFF).contains(&cp) {
            // A high surrogate must be followed by an escaped low surrogate.
            if !starts_with(path, i, "\\u") {
                return err("Missing low surrogate in Protection field path");
            }
            let (low, next) = unicode_escape(path, i + 1)?;
            i = next;
            if !(0xDC00..=0xDFFF).contains(&low) {
                return err("Invalid low surrogate in Protection field path");
            }
            cp = 0x10000 + ((cp - 0xD800) << 10) + (low - 0xDC00);
        } else if (0xDC00..=0xDFFF).contains(&cp) {
            return err("Unpaired low surrogate in Protection field path");
        }
        match char::from_u32(cp) {
            Some(ch) => value.push(ch),
            None => return err("Invalid Unicode escape in Protection field path"),
        }
    }
    err("Unterminated quoted member in Protection field path")
}

fn is_integer_index(token: &str) -> bool {
    let digits = token.strip_prefix('-').unwrap_or(token);
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return false;
    }
    digits == "0" || !digits.starts_with('0')
}

fn is_bare_legacy_key(token: &str) -> bool {
    let mut chars = token.chars();
    chars
        .next()
        .is_some_and(|c| c.is_ascii_alphabetic() || c == '_')
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_')
}

/// Parse definite Protection path tokens and the internal historical wildcards.
///
/// Accepted: `$.field`, `$['literal.dot']`, `$.items[].secret`, `$.items[*].secret`,
/// `$.items[-1].secret` and legacy bare path names. Filters, recursive descent and
/// other multi-path expressions are rejected.
pub fn parse_protection_path(path: &str) -> Result<Vec<Seg>, PathError> {
    if pystr::strip(path).is_empty() {
        return Ok(Vec::new());
    }
    let text = normalized(path);
    if text.len() == 1 {
        return Ok(Vec::new());
    }
    let mut tokens = Vec::new();
    let mut i = 1;
    while i < text.len() {
        let marker = text[i];
        if marker == '.' {
            i += 1;
            let begin = i;
            while i < text.len() && text[i] != '.' && text[i] != '[' {
                i += 1;
            }
            let name: String = text[begin..i].iter().collect();
            if name.is_empty() || name.contains(']') {
                return err("Invalid dot-notation Protection field path");
            }
            tokens.push(Seg::Key(name));
            continue;
        }
        if marker != '[' {
            return err("Invalid Protection field path selector");
        }
        if starts_with(&text, i, "[]") {
            tokens.push(Seg::Wildcard);
            i += 2;
            continue;
        }
        if starts_with(&text, i, "[*]") || starts_with(&text, i, "[:]") {
            tokens.push(Seg::Wildcard);
            i += 3;
            continue;
        }
        if starts_with(&text, i, "[::]") {
            tokens.push(Seg::Wildcard);
            i += 4;
            continue;
        }
        if i + 1 < text.len() && (text[i + 1] == '\'' || text[i + 1] == '"') {
            let (member, end) = read_quoted_key(&text, i + 1)?;
            if end >= text.len() || text[end] != ']' {
                return err("Missing bracket after quoted Protection member");
            }
            tokens.push(Seg::Key(member));
            i = end + 1;
            continue;
        }
        let Some(close) = text[i + 1..]
            .iter()
            .position(|&c| c == ']')
            .map(|p| p + i + 1)
        else {
            return err("Unclosed bracket in Protection field path");
        };
        let token: String = text[i + 1..close].iter().collect();
        if is_integer_index(&token) {
            tokens.push(Seg::Index(Index {
                value: token.parse().ok(),
                text: token,
            }));
        } else if is_bare_legacy_key(&token) {
            tokens.push(Seg::Key(token));
        } else {
            return err("Unsupported Protection path bracket selector");
        }
        i = close + 1;
    }
    Ok(tokens)
}

/// Mark selector tokens that explicitly quote object-member boundaries.
///
/// A secondary lexical scan that only records whether each segment was quoted.
pub fn quoted_selector_flags(path: &str) -> Result<Vec<bool>, PathError> {
    let value = normalized(path);
    let mut i = 1;
    let mut flags = Vec::new();
    while i < value.len() {
        if value[i] == '.' {
            i += 1;
            while i < value.len() && value[i] != '.' && value[i] != '[' {
                i += 1;
            }
            flags.push(false);
        } else if value[i] == '[' {
            if i + 1 < value.len() && (value[i + 1] == '\'' || value[i + 1] == '"') {
                let quote = value[i + 1];
                i += 2;
                while i < value.len() {
                    if value[i] == '\\' {
                        i += 2;
                    } else if value[i] == quote {
                        i += 1;
                        break;
                    } else {
                        i += 1;
                    }
                }
                if i >= value.len() || value[i] != ']' {
                    return err("Malformed quoted Protection selector");
                }
                i += 1;
                flags.push(true);
            } else {
                let Some(end) = value[i + 1..]
                    .iter()
                    .position(|&c| c == ']')
                    .map(|p| p + i + 1)
                else {
                    return err("Unclosed Protection selector");
                };
                i = end + 1;
                flags.push(false);
            }
        } else {
            return err("Unexpected Protection selector boundary");
        }
    }
    Ok(flags)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn key(s: &str) -> Seg {
        Seg::Key(s.to_owned())
    }

    fn idx(i: i64) -> Seg {
        Seg::Index(Index {
            value: Some(i),
            text: i.to_string(),
        })
    }

    #[test]
    fn parses_supported_selectors() {
        assert_eq!(
            parse_protection_path("$.user.email").unwrap(),
            vec![key("user"), key("email")]
        );
        assert_eq!(
            parse_protection_path("$['user.email']").unwrap(),
            vec![key("user.email")]
        );
        assert_eq!(
            parse_protection_path("$['items'][*]['a.b']").unwrap(),
            vec![key("items"), Seg::Wildcard, key("a.b")]
        );
        assert_eq!(
            parse_protection_path("$.arr[-1].value").unwrap(),
            vec![key("arr"), idx(-1), key("value")]
        );
        assert_eq!(parse_protection_path("$['']").unwrap(), vec![key("")]);
        assert_eq!(
            parse_protection_path("$[\"a'b\"]").unwrap(),
            vec![key("a'b")]
        );
        assert_eq!(parse_protection_path("email").unwrap(), vec![key("email")]);
        assert_eq!(parse_protection_path("  $  ").unwrap(), vec![]);
        assert_eq!(
            parse_protection_path("$['\\ud83d\\ude00']").unwrap(),
            vec![key("\u{1F600}")]
        );
        assert_eq!(
            parse_protection_path("$.a[bc_1]").unwrap(),
            vec![key("a"), key("bc_1")]
        );
    }

    #[test]
    fn rejects_with_python_messages() {
        let msg = |p: &str| parse_protection_path(p).unwrap_err().0;
        assert_eq!(msg("$["), "Unclosed bracket in Protection field path");
        assert_eq!(msg("$x"), "Invalid Protection field path selector");
        assert_eq!(msg("$..a"), "Invalid dot-notation Protection field path");
        assert_eq!(
            msg("$[?(@.a)]"),
            "Unsupported Protection path bracket selector"
        );
        assert_eq!(
            msg("$['[]']"),
            "Ambiguous literal '[]' member requires a versioned path"
        );
        assert_eq!(
            msg("$['\\ud800']"),
            "Missing low surrogate in Protection field path"
        );
        assert_eq!(
            msg("$['\\udc00']"),
            "Unpaired low surrogate in Protection field path"
        );
        assert_eq!(
            msg("$['a\\q']"),
            "Unsupported escape in Protection field path"
        );
        assert_eq!(
            msg("$['a'"),
            "Missing bracket after quoted Protection member"
        );
        assert_eq!(
            msg("$['a"),
            "Unterminated quoted member in Protection field path"
        );
        assert_eq!(msg("$[01]"), "Unsupported Protection path bracket selector");
    }

    #[test]
    fn big_indexes_never_resolve() {
        let segs = parse_protection_path("$.a[99999999999999999999999]").unwrap();
        let Seg::Index(ix) = &segs[1] else {
            panic!("index expected")
        };
        assert_eq!(ix.value, None);
        assert_eq!(ix.resolve(3), None);
        assert_eq!(
            Index {
                value: Some(-3),
                text: "-3".into()
            }
            .resolve(3),
            Some(0)
        );
    }

    #[test]
    fn quoted_flags_follow_tokens() {
        assert_eq!(
            quoted_selector_flags("$.a['b.c'][0][]").unwrap(),
            vec![false, true, false, false]
        );
        assert_eq!(
            quoted_selector_flags("$['a").unwrap_err().0,
            "Malformed quoted Protection selector"
        );
    }
}
