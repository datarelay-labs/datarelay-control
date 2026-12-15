//! Python `str` helpers that the Python control plane relied on implicitly.
//!
//! Operator-visible messages and configuration normalization must stay
//! byte-for-byte identical after the data plane moved to Rust, so the few
//! Python string primitives used on that path are reproduced here.

/// `str.isspace()` for a single character (Unicode White_Space plus the ASCII
/// separators `\x1c`..`\x1f`, which Python treats as whitespace).
#[must_use]
pub fn is_space(c: char) -> bool {
    matches!(
        c,
        '\t' | '\n'
            | '\u{0b}'
            | '\u{0c}'
            | '\r'
            | '\u{1c}'..='\u{1f}'
            | ' '
            | '\u{85}'
            | '\u{a0}'
            | '\u{1680}'
            | '\u{2000}'..='\u{200a}'
            | '\u{2028}'
            | '\u{2029}'
            | '\u{202f}'
            | '\u{205f}'
            | '\u{3000}'
    )
}

/// `str.strip()` without arguments.
#[must_use]
pub fn strip(s: &str) -> &str {
    s.trim_matches(is_space)
}

/// True when `str.strip()` would return the empty string.
#[must_use]
pub fn is_blank(s: &str) -> bool {
    s.chars().all(is_space)
}

/// `str.isprintable()` for one character (approximation of the Unicode
/// categories Cc, Cf, Co, Zl, Zp and Zs that Python escapes in `repr`).
fn is_printable(c: char) -> bool {
    if c == ' ' {
        return true;
    }
    let cp = c as u32;
    if c.is_control() || is_space(c) {
        return false;
    }
    !matches!(
        cp,
        0x00AD
            | 0x0600..=0x0605
            | 0x061C
            | 0x06DD
            | 0x070F
            | 0x08E2
            | 0x180E
            | 0x200B..=0x200F
            | 0x202A..=0x202E
            | 0x2060..=0x2064
            | 0x2066..=0x206F
            | 0xFEFF
            | 0xFFF9..=0xFFFB
            | 0x110BD
            | 0x110CD
            | 0x13430..=0x1343F
            | 0x1BCA0..=0x1BCA3
            | 0x1D173..=0x1D17A
            | 0xE0001
            | 0xE0020..=0xE007F
            | 0xE000..=0xF8FF
            | 0xF0000..=0xFFFFD
            | 0x100000..=0x10FFFD
    )
}

/// `repr(s)` for a Python `str`.
#[must_use]
pub fn repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(s.len() + 2);
    out.push(quote);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if (' '..='~').contains(&c) => out.push(c),
            c if c.is_ascii() || !is_printable(c) => {
                let cp = c as u32;
                if cp < 0x100 {
                    out.push_str(&format!("\\x{cp:02x}"));
                } else if cp < 0x10000 {
                    out.push_str(&format!("\\u{cp:04x}"));
                } else {
                    out.push_str(&format!("\\U{cp:08x}"));
                }
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strip_matches_python() {
        assert_eq!(strip("\u{1c} a b \u{3000}"), "a b");
        assert!(is_blank(" \t\n"));
        assert!(!is_blank("\u{200b}"));
    }

    #[test]
    fn repr_matches_python() {
        assert_eq!(repr("abc"), "'abc'");
        assert_eq!(repr("it's"), "\"it's\"");
        assert_eq!(repr("a\"b'c"), "'a\"b\\'c'");
        assert_eq!(repr("tab\there\n"), "'tab\\there\\n'");
        assert_eq!(repr("\u{0}\u{7f}"), "'\\x00\\x7f'");
        assert_eq!(repr("이름é"), "'이름é'");
        assert_eq!(repr("\u{a0}\u{200b}"), "'\\xa0\\u200b'");
        assert_eq!(repr("\u{1F600}"), "'\u{1F600}'");
    }
}
