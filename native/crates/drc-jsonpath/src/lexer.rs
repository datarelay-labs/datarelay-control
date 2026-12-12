//! Lexer reproducing the token rules of jsonpath-ng 1.16 (PLY based).

use crate::error::ParseError;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Tok {
    /// One of `* . [ ] ( ) $ , : | & ~`
    Lit(char),
    DoubleDot,
    /// Canonical decimal text (no leading zeros) and the saturated `i64` value.
    Number {
        canon: String,
        value: i64,
    },
    Id {
        value: String,
        quoted: bool,
    },
    Named(String),
    Where,
    WhereNot,
}

impl Tok {
    pub fn type_name(&self) -> &'static str {
        match self {
            Tok::Lit(_) => "literal",
            Tok::DoubleDot => "DOUBLEDOT",
            Tok::Number { .. } => "NUMBER",
            Tok::Id { .. } => "ID",
            Tok::Named(_) => "NAMED_OPERATOR",
            Tok::Where => "WHERE",
            Tok::WhereNot => "WHERENOT",
        }
    }

    pub fn display_value(&self) -> String {
        match self {
            Tok::Lit(c) => c.to_string(),
            Tok::DoubleDot => "..".to_owned(),
            Tok::Number { canon, .. } => canon.clone(),
            Tok::Id { value, .. } => value.clone(),
            Tok::Named(n) => n.clone(),
            Tok::Where => "where".to_owned(),
            Tok::WhereNot => "wherenot".to_owned(),
        }
    }
}

#[derive(Debug, Clone)]
pub struct Token {
    pub tok: Tok,
    pub line: usize,
    pub col: usize,
}

const LITERALS: [char; 12] = ['*', '.', '[', ']', '(', ')', '$', ',', ':', '|', '&', '~'];

fn is_id_start(c: char) -> bool {
    c.is_ascii_alphabetic()
        || c == '_'
        || c == '@'
        || ('\u{4E00}'..='\u{9FA5}').contains(&c)
        || ('\u{1F600}'..='\u{1F64F}').contains(&c)
}

fn is_id_continue(c: char) -> bool {
    is_id_start(c) || c.is_ascii_digit() || c == '-'
}

fn canonical_number(text: &str) -> (String, i64) {
    let (neg, digits) = match text.strip_prefix('-') {
        Some(d) => (true, d),
        None => (false, text),
    };
    let trimmed = digits.trim_start_matches('0');
    let trimmed = if trimmed.is_empty() { "0" } else { trimmed };
    let canon = if neg && trimmed != "0" {
        format!("-{trimmed}")
    } else {
        trimmed.to_owned()
    };
    let value = canon
        .parse::<i64>()
        .unwrap_or(if neg { i64::MIN } else { i64::MAX });
    (canon, value)
}

/// Tokenize `src` exactly like jsonpath-ng's lexer, raising on the same inputs.
pub fn tokenize(src: &str) -> Result<Vec<Token>, ParseError> {
    let chars: Vec<char> = src.chars().collect();
    let mut tokens = Vec::new();
    let mut i = 0usize;
    let mut line = 1usize;
    let mut latest_newline = 0usize;
    while i < chars.len() {
        let c = chars[i];
        let col = i - latest_newline;
        match c {
            ' ' | '\t' => i += 1,
            '\n' => {
                line += 1;
                latest_newline = i;
                i += 1;
            }
            _ if is_id_start(c) => {
                let start = i;
                while i < chars.len() && is_id_continue(chars[i]) {
                    i += 1;
                }
                let text: String = chars[start..i].iter().collect();
                let tok = match text.as_str() {
                    "where" => Tok::Where,
                    "wherenot" => Tok::WhereNot,
                    _ => Tok::Id {
                        value: text,
                        quoted: false,
                    },
                };
                tokens.push(Token { tok, line, col });
            }
            '-' | '0'..='9' => {
                let start = i;
                if c == '-' {
                    i += 1;
                }
                let digits_start = i;
                while i < chars.len() && chars[i].is_ascii_digit() {
                    i += 1;
                }
                if i == digits_start {
                    return Err(ParseError::lexer(format!(
                        "Error on line {line}, col {col}: Unexpected character: {c} "
                    )));
                }
                let text: String = chars[start..i].iter().collect();
                let (canon, value) = canonical_number(&text);
                tokens.push(Token {
                    tok: Tok::Number { canon, value },
                    line,
                    col,
                });
            }
            '\'' | '"' => {
                let (value, next) = quoted(&chars, i, c, line, latest_newline)?;
                i = next;
                tokens.push(Token {
                    tok: Tok::Id {
                        value,
                        quoted: true,
                    },
                    line,
                    col,
                });
            }
            '`' => {
                let mut value = String::new();
                i += 1;
                loop {
                    let Some(&ch) = chars.get(i) else {
                        return Err(ParseError::lexer(
                            "Unexpected EOF in string literal or identifier".to_owned(),
                        ));
                    };
                    match ch {
                        '`' => {
                            i += 1;
                            break;
                        }
                        '\\' => match chars.get(i + 1) {
                            Some(&n) if n != '\n' => {
                                value.push(n);
                                i += 2;
                            }
                            _ => {
                                return Err(ParseError::lexer(format!(
                                    "Error on line {line}, col {} while lexing backquoted operator: Unexpected character: \\",
                                    i - latest_newline
                                )));
                            }
                        },
                        other => {
                            value.push(other);
                            i += 1;
                        }
                    }
                }
                tokens.push(Token {
                    tok: Tok::Named(value),
                    line,
                    col,
                });
            }
            '.' if chars.get(i + 1) == Some(&'.') => {
                tokens.push(Token {
                    tok: Tok::DoubleDot,
                    line,
                    col,
                });
                i += 2;
            }
            _ if LITERALS.contains(&c) => {
                tokens.push(Token {
                    tok: Tok::Lit(c),
                    line,
                    col,
                });
                i += 1;
            }
            _ => {
                return Err(ParseError::lexer(format!(
                    "Error on line {line}, col {col}: Unexpected character: {c} "
                )));
            }
        }
    }
    Ok(tokens)
}

fn quoted(
    chars: &[char],
    open_at: usize,
    quote: char,
    line: usize,
    latest_newline: usize,
) -> Result<(String, usize), ParseError> {
    let kind = if quote == '\'' {
        "singlequoted"
    } else {
        "doublequoted"
    };
    let mut value = String::new();
    let mut i = open_at + 1;
    loop {
        let Some(&ch) = chars.get(i) else {
            return Err(ParseError::lexer(
                "Unexpected EOF in string literal or identifier".to_owned(),
            ));
        };
        if ch == quote {
            return Ok((value, i + 1));
        }
        if ch == '\\' {
            match chars.get(i + 1) {
                Some(&n) if n != '\n' => {
                    value.push(n);
                    i += 2;
                    continue;
                }
                _ => {
                    return Err(ParseError::lexer(format!(
                        "Error on line {line}, col {} while lexing {kind} field: Unexpected character: \\",
                        i - latest_newline
                    )));
                }
            }
        }
        value.push(ch);
        i += 1;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn kinds(src: &str) -> Vec<String> {
        tokenize(src)
            .unwrap()
            .iter()
            .map(|t| format!("{}:{}", t.tok.type_name(), t.tok.display_value()))
            .collect()
    }

    #[test]
    fn ids_allow_dash_at_sign_digits_but_not_leading_digit() {
        assert_eq!(kinds("a-b"), ["ID:a-b"]);
        assert_eq!(kinds("@timestamp"), ["ID:@timestamp"]);
        assert_eq!(kinds("1a"), ["NUMBER:1", "ID:a"]);
    }

    #[test]
    fn numbers_are_canonicalised() {
        assert_eq!(kinds("007"), ["NUMBER:7"]);
        assert_eq!(kinds("-0"), ["NUMBER:0"]);
        assert_eq!(kinds("-12"), ["NUMBER:-12"]);
    }

    #[test]
    fn doubledot_and_literals() {
        assert_eq!(
            kinds("$..a.*"),
            [
                "literal:$",
                "DOUBLEDOT:..",
                "ID:a",
                "literal:.",
                "literal:*"
            ]
        );
    }

    #[test]
    fn unquoted_non_ascii_is_a_lexer_error_but_quoted_works() {
        assert!(tokenize("$.이름").is_err());
        assert_eq!(
            kinds("$['이름']"),
            ["literal:$", "literal:[", "ID:이름", "literal:]"]
        );
    }

    #[test]
    fn reserved_words_are_not_ids() {
        assert_eq!(kinds("where"), ["WHERE:where"]);
        assert_eq!(kinds("'where'"), ["ID:where"]);
    }

    #[test]
    fn quote_escapes_keep_the_escaped_char() {
        assert_eq!(kinds(r"'a\'b'"), ["ID:a'b"]);
        assert!(tokenize("'abc").is_err());
    }
}
