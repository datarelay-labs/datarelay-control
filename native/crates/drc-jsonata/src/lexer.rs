//! Tokenizer (port of `jsonata.tokenizer`).
//!
//! Positions are character (code point) offsets, like Python string indexes.
//! Out-of-range reads that raise `IndexError` in the reference implementation
//! (for example a trailing comment) report the same Python error.

use std::sync::Arc;

use crate::error::{JErr, JResult};
use crate::regex::JRegex;
use crate::value::Num;

/// Binding powers of the operator table.
pub(crate) fn operator_bp(op: &str) -> Option<i64> {
    Some(match op {
        "." => 75,
        "[" | "(" | "@" | "#" | ";" | ":" => 80,
        "]" | "}" | ")" | "," | "!" | "~" => 0,
        "{" => 70,
        "?" | "|" | ".." => 20,
        "+" | "-" | "&" => 50,
        "*" | "/" | "%" | "**" => 60,
        "=" | "<" | ">" | "^" | "!=" | "<=" | ">=" | "~>" | "?:" | "??" | "in" => 40,
        ":=" => 10,
        "and" => 30,
        "or" => 25,
        _ => return None,
    })
}

fn is_operator_char(c: char) -> bool {
    matches!(
        c,
        '.' | '['
            | ']'
            | '{'
            | '}'
            | '('
            | ')'
            | ','
            | '@'
            | '#'
            | ';'
            | ':'
            | '?'
            | '+'
            | '-'
            | '*'
            | '/'
            | '%'
            | '|'
            | '='
            | '<'
            | '>'
            | '^'
            | '&'
            | '!'
            | '~'
    )
}

fn is_ws(c: char) -> bool {
    matches!(c, ' ' | '\t' | '\n' | '\r')
}

#[derive(Debug, Clone)]
pub(crate) enum TokVal {
    Name(String),
    Variable(String),
    Operator(String),
    Str(String),
    Num(Num),
    Bool(bool),
    Null,
    Regex(Arc<JRegex>),
}

#[derive(Debug, Clone)]
pub(crate) struct Token {
    pub value: TokVal,
    pub position: i64,
}

pub(crate) fn index_error() -> JErr {
    JErr::py("IndexError", "string index out of range")
}

pub(crate) struct Lexer {
    path: Vec<char>,
    pub position: usize,
    depth: i64,
}

impl Lexer {
    pub fn new(source: &str) -> Self {
        Self {
            path: source.chars().collect(),
            position: 0,
            depth: 0,
        }
    }

    pub fn len(&self) -> usize {
        self.path.len()
    }

    fn at(&self, i: usize) -> JResult<char> {
        self.path.get(i).copied().ok_or_else(index_error)
    }

    fn create(&self, value: TokVal) -> Token {
        Token {
            value,
            position: self.position as i64,
        }
    }

    fn is_closing_slash(&self, position: usize) -> bool {
        if self.path[position] == '/' && self.depth == 0 {
            let mut count = 0usize;
            // Python negative indexes wrap around; the regex body always follows a '/',
            // so the scan stops before reaching index 0.
            while position > count && self.path[position - (count + 1)] == '\\' {
                count += 1;
            }
            return count % 2 == 0;
        }
        false
    }

    fn scan_regex(&mut self) -> JResult<Arc<JRegex>> {
        let start = self.position;
        while self.position < self.path.len() {
            let current = self.path[self.position];
            if self.is_closing_slash(self.position) {
                let pattern: String = self.path[start..self.position].iter().collect();
                if pattern.is_empty() {
                    return Err(JErr::code("S0301", self.position as i64));
                }
                self.position += 1;
                let flag_start = self.position;
                while self.position < self.path.len()
                    && matches!(self.path[self.position], 'i' | 'm')
                {
                    self.position += 1;
                }
                let flags: String = self.path[flag_start..self.position].iter().collect();
                return JRegex::compile(&pattern, flags.contains('i'), flags.contains('m'))
                    .map(Arc::new);
            }
            let prev = if self.position == 0 {
                self.path[self.path.len() - 1]
            } else {
                self.path[self.position - 1]
            };
            if matches!(current, '(' | '[' | '{') && prev != '\\' {
                self.depth += 1;
            }
            if matches!(current, ')' | ']' | '}') && prev != '\\' {
                self.depth -= 1;
            }
            self.position += 1;
        }
        Err(JErr::code("S0302", self.position as i64))
    }

    pub fn next(&mut self, prefix: bool) -> JResult<Option<Token>> {
        loop {
            if self.position >= self.path.len() {
                return Ok(None);
            }
            let mut current = self.path[self.position];
            while self.position < self.path.len() && is_ws(current) {
                self.position += 1;
                if self.position >= self.path.len() {
                    return Ok(None);
                }
                current = self.path[self.position];
            }
            if current == '/' && self.at(self.position + 1)? == '*' {
                self.position += 2;
                current = self.at(self.position)?;
                while !(current == '*' && self.at(self.position + 1)? == '/') {
                    self.position += 1;
                    current = self.at(self.position)?;
                }
                self.position += 2;
                // The reference implementation reads the character after the comment.
                self.at(self.position)?;
                continue;
            }
            return self.next_token(prefix, current);
        }
    }

    fn next_token(&mut self, prefix: bool, current: char) -> JResult<Option<Token>> {
        if !prefix && current == '/' {
            self.position += 1;
            let re = self.scan_regex()?;
            return Ok(Some(self.create(TokVal::Regex(re))));
        }
        let have_more = self.position + 1 < self.path.len();
        if have_more {
            let next = self.path[self.position + 1];
            let two = match (current, next) {
                ('.', '.') => Some(".."),
                (':', '=') => Some(":="),
                ('!', '=') => Some("!="),
                ('>', '=') => Some(">="),
                ('<', '=') => Some("<="),
                ('*', '*') => Some("**"),
                ('~', '>') => Some("~>"),
                ('?', ':') => Some("?:"),
                ('?', '?') => Some("??"),
                _ => None,
            };
            if let Some(op) = two {
                self.position += 2;
                return Ok(Some(self.create(TokVal::Operator(op.to_string()))));
            }
        }
        if is_operator_char(current) {
            self.position += 1;
            return Ok(Some(self.create(TokVal::Operator(current.to_string()))));
        }
        if current == '"' || current == '\'' {
            return self.scan_string(current).map(Some);
        }
        if let Some(tok) = self.scan_number()? {
            return Ok(Some(tok));
        }
        if current == '`' {
            self.position += 1;
            let end = self.path[self.position..].iter().position(|c| *c == '`');
            if let Some(off) = end {
                let name: String = self.path[self.position..self.position + off]
                    .iter()
                    .collect();
                self.position += off + 1;
                return Ok(Some(self.create(TokVal::Name(name))));
            }
            self.position = self.path.len();
            return Err(JErr::code("S0105", self.position as i64));
        }
        let mut i = self.position;
        loop {
            let stop =
                i == self.path.len() || is_ws(self.path[i]) || is_operator_char(self.path[i]);
            if stop {
                if self.path[self.position] == '$' {
                    let name: String = self.path[self.position + 1..i].iter().collect();
                    self.position = i;
                    return Ok(Some(self.create(TokVal::Variable(name))));
                }
                let name: String = self.path[self.position..i].iter().collect();
                self.position = i;
                let value = match name.as_str() {
                    "or" | "in" | "and" => TokVal::Operator(name),
                    "true" => TokVal::Bool(true),
                    "false" => TokVal::Bool(false),
                    "null" => TokVal::Null,
                    _ => {
                        if self.position == self.path.len() && name.is_empty() {
                            return Ok(None);
                        }
                        TokVal::Name(name)
                    }
                };
                return Ok(Some(self.create(value)));
            }
            i += 1;
        }
    }

    fn scan_string(&mut self, quote: char) -> JResult<Token> {
        self.position += 1;
        let mut out = String::new();
        let mut pending_high: Option<u32> = None;
        while self.position < self.path.len() {
            let mut current = self.path[self.position];
            if current == '\\' {
                self.position += 1;
                current = self.at(self.position)?;
                let simple = match current {
                    '"' => Some('"'),
                    '\\' => Some('\\'),
                    '/' => Some('/'),
                    'b' => Some('\u{8}'),
                    'f' => Some('\u{c}'),
                    'n' => Some('\n'),
                    'r' => Some('\r'),
                    't' => Some('\t'),
                    _ => None,
                };
                if let Some(c) = simple {
                    flush_surrogate(&mut out, &mut pending_high);
                    out.push(c);
                } else if current == 'u' {
                    let end = (self.position + 5).min(self.path.len());
                    let octets: String = self.path[self.position + 1..end].iter().collect();
                    if !octets.is_empty() && octets.chars().all(|c| c.is_ascii_hexdigit()) {
                        let code = u32::from_str_radix(&octets, 16).unwrap_or(0);
                        push_code_unit(&mut out, &mut pending_high, code);
                        self.position += 4;
                    } else {
                        return Err(JErr::code("S0104", self.position as i64));
                    }
                } else {
                    return Err(JErr::with1(
                        "S0301",
                        self.position as i64,
                        current.to_string(),
                    ));
                }
            } else if current == quote {
                flush_surrogate(&mut out, &mut pending_high);
                self.position += 1;
                let mut tok = self.create(TokVal::Str(out));
                tok.position = self.position as i64;
                return Ok(tok);
            } else {
                flush_surrogate(&mut out, &mut pending_high);
                out.push(current);
            }
            self.position += 1;
        }
        Err(JErr::code("S0101", self.position as i64))
    }

    fn scan_number(&mut self) -> JResult<Option<Token>> {
        // ^-?(0|([1-9][0-9]*))(\.[0-9]+)?([Ee][-+]?[0-9]+)?
        let p = &self.path[self.position..];
        let mut i = 0;
        if p.first() == Some(&'-') {
            i += 1;
        }
        match p.get(i) {
            Some('0') => i += 1,
            Some(c) if c.is_ascii_digit() => {
                while p.get(i).is_some_and(char::is_ascii_digit) {
                    i += 1;
                }
            }
            _ => return Ok(None),
        }
        if p.get(i) == Some(&'.') && p.get(i + 1).is_some_and(char::is_ascii_digit) {
            i += 1;
            while p.get(i).is_some_and(char::is_ascii_digit) {
                i += 1;
            }
        }
        if matches!(p.get(i), Some('e' | 'E')) {
            let mut j = i + 1;
            if matches!(p.get(j), Some('+' | '-')) {
                j += 1;
            }
            if p.get(j).is_some_and(char::is_ascii_digit) {
                while p.get(j).is_some_and(char::is_ascii_digit) {
                    j += 1;
                }
                i = j;
            }
        }
        let text: String = p[..i].iter().collect();
        let value: f64 = text.parse().unwrap_or(f64::NAN);
        if value.is_finite() {
            let tok_pos = self.position;
            self.position += i;
            let num = crate::number::convert_f64(value)
                .map_err(|_| JErr::code("S0102", tok_pos as i64))?;
            let mut tok = self.create(TokVal::Num(num));
            tok.position = self.position as i64;
            return Ok(Some(tok));
        }
        Err(JErr::code("S0102", self.position as i64))
    }
}

/// Python `chr()` of UTF-16 code units: surrogate pairs from consecutive escapes
/// combine (as JSON decoders do); lone surrogates become U+FFFD.
fn push_code_unit(out: &mut String, pending_high: &mut Option<u32>, code: u32) {
    if (0xD800..0xDC00).contains(&code) {
        flush_surrogate(out, pending_high);
        *pending_high = Some(code);
        return;
    }
    if (0xDC00..0xE000).contains(&code) {
        if let Some(high) = pending_high.take() {
            let c = 0x10000 + ((high - 0xD800) << 10) + (code - 0xDC00);
            out.push(char::from_u32(c).unwrap_or('\u{FFFD}'));
        } else {
            out.push('\u{FFFD}');
        }
        return;
    }
    flush_surrogate(out, pending_high);
    out.push(char::from_u32(code).unwrap_or('\u{FFFD}'));
}

fn flush_surrogate(out: &mut String, pending_high: &mut Option<u32>) {
    if pending_high.take().is_some() {
        out.push('\u{FFFD}');
    }
}
