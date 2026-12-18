//! `$match`, `$contains`, `$replace` and `$split` (Python `re` semantics).

use std::sync::Arc;

use super::{arg, py_int, reject_null};
use crate::error::{JErr, JResult};
use crate::eval::Ev;
use crate::regex::{JRegex, Spans, char_index};
use crate::value::{Func, JV, new_obj_map};

fn regex_of(v: &JV) -> Option<&Arc<JRegex>> {
    match v {
        JV::Func(f) => match &**f {
            Func::Regex(r) => Some(r),
            _ => None,
        },
        _ => None,
    }
}

fn no_attribute(v: &JV, attr: &str) -> JErr {
    JErr::py(
        "AttributeError",
        format!("'{}' object has no attribute '{attr}'", v.py_type_name()),
    )
}

fn group_text(text: &str, spans: &Spans, i: usize) -> JV {
    match spans.get(i).copied().flatten() {
        Some((s, e)) => JV::str(&text[s..e]),
        None => JV::Undef,
    }
}

pub(super) fn contains(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (string, token) = (arg(args, 0), arg(args, 1));
    reject_null(&[token])?;
    if string.is_undef() || token.is_undef() || matches!(string, JV::Null) {
        return Ok(JV::Undef);
    }
    let JV::Str(s) = string else {
        return Err(no_attribute(string, "find"));
    };
    match token {
        JV::Str(t) => Ok(JV::Bool(s.contains(&**t))),
        _ => match regex_of(token) {
            Some(re) => Ok(JV::Bool(re.search_at(s, 0)?.is_some())),
            None => Err(JErr::py(
                "RuntimeError",
                format!("unknown type to match: {}", replacement_str(token)?),
            )),
        },
    }
}

pub(super) fn match_(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (string, regex, limit) = (arg(args, 0), arg(args, 1), arg(args, 2));
    if string.is_undef() {
        return Ok(JV::Undef);
    }
    reject_null(&[string])?;
    if matches!(limit, JV::Null) {
        // `limit < 0` with `NULL_VALUE`.
        return Err(JErr::type_error(
            "'<' not supported between instances of 'NullValue' and 'int'",
        ));
    }
    if limit.is_number()
        && crate::value::num_cmp(limit, &JV::Int(0)) == Some(std::cmp::Ordering::Less)
    {
        return Err(JErr::new("D3040", -1, limit.arg(), None, None));
    }
    let Some(re) = regex_of(regex) else {
        return Err(no_attribute(regex, "finditer"));
    };
    let JV::Str(text) = string else {
        return Err(JErr::type_error("expected string or bytes-like object"));
    };
    let max = match limit {
        JV::Undef => usize::MAX,
        JV::Float(f) => f.ceil().max(0.0) as usize,
        other => py_int(other)?
            .to_i64()
            .map_or(usize::MAX, |v| v.max(0) as usize),
    };
    let mut out = Vec::new();
    if max > 0 {
        for spans in re.find_iter(text)?.into_iter().take(max) {
            let (s, _) = spans[0].unwrap_or((0, 0));
            let mut m = new_obj_map();
            m.insert(Arc::from("match"), group_text(text, &spans, 0));
            m.insert(Arc::from("index"), JV::Int(char_index(text, s) as i64));
            let groups = (1..spans.len())
                .map(|g| group_text(text, &spans, g))
                .collect();
            m.insert(Arc::from("groups"), JV::list(groups));
            out.push(JV::obj(m));
        }
    }
    Ok(JV::seq(out))
}

// ----- replacement templates (re._parser.parse_template) -----

enum Piece {
    Lit(String),
    Group(usize),
}

struct Tok {
    chars: Vec<char>,
    index: usize,
    next: Option<String>,
    source: String,
}

fn re_error(msg: &str, source: &str, pos: usize) -> JErr {
    let mut m = format!("{msg} at position {pos}");
    if source.contains('\n') {
        let chars: Vec<char> = source.chars().collect();
        let before: String = chars[..pos.min(chars.len())].iter().collect();
        let lineno = before.matches('\n').count() + 1;
        let colno = match before.rfind('\n') {
            Some(i) => pos - before[..i].chars().count(),
            None => pos + 1,
        };
        m = format!("{m} (line {lineno}, column {colno})");
    }
    JErr::py("error", m)
}

impl Tok {
    fn new(source: &str) -> JResult<Self> {
        let mut t = Tok {
            chars: source.chars().collect(),
            index: 0,
            next: None,
            source: source.to_string(),
        };
        t.advance()?;
        Ok(t)
    }

    fn advance(&mut self) -> JResult<()> {
        if self.index >= self.chars.len() {
            self.next = None;
            return Ok(());
        }
        let mut s = self.chars[self.index].to_string();
        if s == "\\" {
            self.index += 1;
            match self.chars.get(self.index) {
                Some(c) => s.push(*c),
                None => {
                    return Err(re_error(
                        "bad escape (end of pattern)",
                        &self.source,
                        self.chars.len() - 1,
                    ));
                }
            }
        }
        self.index += 1;
        self.next = Some(s);
        Ok(())
    }

    fn get(&mut self) -> JResult<Option<String>> {
        let this = self.next.take();
        self.advance()?;
        Ok(this)
    }

    fn tell(&self) -> usize {
        self.index - self.next.as_ref().map_or(0, |n| n.chars().count())
    }

    fn error(&self, msg: &str, offset: usize) -> JErr {
        re_error(msg, &self.source, self.tell().saturating_sub(offset))
    }

    fn next_is(&self, pred: impl Fn(char) -> bool) -> bool {
        self.next
            .as_ref()
            .is_some_and(|n| n.chars().count() == 1 && n.chars().next().is_some_and(&pred))
    }
}

fn is_identifier(s: &str) -> bool {
    let mut it = s.chars();
    match it.next() {
        Some(c) if c == '_' || c.is_alphabetic() => it.all(|c| c == '_' || c.is_alphanumeric()),
        _ => false,
    }
}

fn parse_template(source: &str, re: &JRegex) -> JResult<Vec<Piece>> {
    let groups = re.group_count();
    let mut s = Tok::new(source)?;
    let mut result = Vec::new();
    let mut literal = String::new();
    let add_group = |s: &Tok,
                     literal: &mut String,
                     result: &mut Vec<Piece>,
                     index: usize,
                     pos: usize|
     -> JResult<()> {
        if index > groups {
            return Err(s.error(&format!("invalid group reference {index}"), pos));
        }
        if !literal.is_empty() {
            result.push(Piece::Lit(std::mem::take(literal)));
        }
        result.push(Piece::Group(index));
        Ok(())
    };
    while let Some(this) = s.get()? {
        let mut cs = this.chars();
        let first = cs.next().unwrap_or('\0');
        if first != '\\' {
            literal.push_str(&this);
            continue;
        }
        let c = cs.next().unwrap_or('\0');
        if c == 'g' {
            if s.next.as_deref() == Some("<") {
                s.get()?;
            } else {
                return Err(s.error("missing <", 0));
            }
            let mut name = String::new();
            loop {
                let n = s.next.clone();
                s.advance()?;
                match n {
                    None => {
                        if name.is_empty() {
                            return Err(s.error("missing group name", 0));
                        }
                        return Err(s.error("missing >, unterminated name", name.chars().count()));
                    }
                    Some(t) if t == ">" => {
                        if name.is_empty() {
                            return Err(s.error("missing group name", 1));
                        }
                        break;
                    }
                    Some(t) => name.push_str(&t),
                }
            }
            let name_len = name.chars().count() + 1;
            let index = if is_identifier(&name) {
                match re.group_index(&name) {
                    Some(i) => i,
                    None => {
                        return Err(JErr::py(
                            "IndexError",
                            format!("unknown group name {}", drc_core::pystr::repr(&name)),
                        ));
                    }
                }
            } else {
                match super::parse_py_int(&name, 10) {
                    Some(b) if !b.is_negative() => b.to_i64().map_or(usize::MAX, |v| v as usize),
                    _ => {
                        return Err(s.error(
                            &format!(
                                "bad character in group name {}",
                                drc_core::pystr::repr(&name)
                            ),
                            name_len,
                        ));
                    }
                }
            };
            add_group(&s, &mut literal, &mut result, index, name_len)?;
        } else if c == '0' {
            let mut digits = String::from("0");
            for _ in 0..2 {
                if s.next_is(|ch| ('0'..='7').contains(&ch)) {
                    if let Some(t) = s.get()? {
                        digits.push_str(&t);
                    }
                } else {
                    break;
                }
            }
            let v = u32::from_str_radix(&digits, 8).unwrap_or(0) & 0xff;
            literal.push(char::from_u32(v).unwrap_or('\0'));
        } else if c.is_ascii_digit() {
            let mut this = this.clone();
            let mut isoctal = false;
            if s.next_is(|ch| ch.is_ascii_digit()) {
                if let Some(t) = s.get()? {
                    this.push_str(&t);
                }
                let second = this.chars().nth(2).unwrap_or('9');
                if ('0'..='7').contains(&c)
                    && ('0'..='7').contains(&second)
                    && s.next_is(|ch| ('0'..='7').contains(&ch))
                {
                    if let Some(t) = s.get()? {
                        this.push_str(&t);
                    }
                    isoctal = true;
                    let v = u32::from_str_radix(&this[1..], 8).unwrap_or(0);
                    if v > 0o377 {
                        return Err(s.error(
                            &format!("octal escape value {this} outside of range 0-0o377"),
                            this.chars().count(),
                        ));
                    }
                    literal.push(char::from_u32(v).unwrap_or('\0'));
                }
            }
            if !isoctal {
                let index: usize = this[1..].parse().unwrap_or(usize::MAX);
                add_group(
                    &s,
                    &mut literal,
                    &mut result,
                    index,
                    this.chars().count() - 1,
                )?;
            }
        } else {
            let esc = match c {
                'a' => Some('\x07'),
                'b' => Some('\x08'),
                'f' => Some('\x0c'),
                'n' => Some('\n'),
                'r' => Some('\r'),
                't' => Some('\t'),
                'v' => Some('\x0b'),
                '\\' => Some('\\'),
                _ => None,
            };
            match esc {
                Some(e) => literal.push(e),
                None => {
                    if c.is_ascii_alphabetic() {
                        return Err(s.error(&format!("bad escape {this}"), this.chars().count()));
                    }
                    literal.push_str(&this);
                }
            }
        }
    }
    if !literal.is_empty() {
        result.push(Piece::Lit(literal));
    }
    Ok(result)
}

fn expand(template: &[Piece], text: &str, spans: &Spans) -> String {
    let mut out = String::new();
    for p in template {
        match p {
            Piece::Lit(l) => out.push_str(l),
            Piece::Group(i) => {
                if let Some((s, e)) = spans.get(*i).copied().flatten() {
                    out.push_str(&text[s..e]);
                }
            }
        }
    }
    out
}

/// `pattern.sub(template, text, count)`.
fn sub_template(re: &JRegex, template: &str, text: &str, count: usize) -> JResult<String> {
    let pieces = parse_template(template, re)?;
    let matches = re.find_iter(text)?;
    let mut out = String::new();
    let mut last = 0;
    for spans in matches
        .iter()
        .take(if count == 0 { usize::MAX } else { count })
    {
        let (s, e) = spans[0].unwrap_or((last, last));
        out.push_str(&text[last..s]);
        out.push_str(&expand(&pieces, text, spans));
        last = e;
    }
    out.push_str(&text[last..]);
    Ok(out)
}

/// `Functions.safe_replacement`: `$n` becomes `\g<n>`, `$$` becomes `$`.
fn safe_replacement(input: &str) -> String {
    let chars: Vec<char> = input.chars().collect();
    let mut step1 = String::new();
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '$'
            && chars
                .get(i + 1)
                .is_some_and(|c| super::decimal_value(*c).is_some())
        {
            // `\d` in Python matches any Unicode decimal digit.
            let mut j = i + 1;
            while j < chars.len() && super::decimal_value(chars[j]).is_some() {
                j += 1;
            }
            let digits: String = chars[i + 1..j].iter().collect();
            step1.push_str(&format!("\\g<{digits}>"));
            i = j;
        } else {
            step1.push(chars[i]);
            i += 1;
        }
    }
    step1.replace("$$", "$")
}

/// The retry loop of `safe_replace_all` / `safe_replace_first`.
fn safe_sub(re: &JRegex, replacement: &str, text: &str, count: usize) -> JResult<Option<String>> {
    let mut replacement = safe_replacement(replacement);
    for _ in 0..10 {
        match sub_template(re, &replacement, text, count) {
            Ok(r) => return Ok(Some(r)),
            Err(e) => {
                let Some(g) = invalid_group_reference(&e) else {
                    return Err(e);
                };
                let (prefix, suffix) = g.split_at(g.len() - 1);
                let replace = if prefix.is_empty() {
                    String::new()
                } else {
                    format!("\\g<{prefix}>{suffix}")
                };
                replacement = replacement.replace(&format!("\\g<{g}>"), &replace);
            }
        }
    }
    Ok(None)
}

fn invalid_group_reference(e: &JErr) -> Option<String> {
    if e.code != "error" {
        return None;
    }
    let rest = e.message.strip_prefix("invalid group reference ")?;
    let digits: String = rest.chars().take_while(char::is_ascii_digit).collect();
    let after = &rest[digits.len()..];
    let pos = after.strip_prefix(" at position ")?;
    if digits.is_empty() || !pos.starts_with(|c: char| c.is_ascii_digit()) {
        return None;
    }
    Some(digits)
}

/// Python `str(value)` of a replacement or token (functions included).
fn replacement_str(v: &JV) -> JResult<String> {
    match v {
        JV::Str(s) => Ok(s.to_string()),
        JV::Func(f) => match &**f {
            // `Parser.Symbol.__str__` of a lambda fails while concatenating its value.
            Func::Lambda(_) => Err(JErr::type_error(
                "can only concatenate str (not \"NoneType\") to str",
            )),
            Func::Native(_) => Ok("<jsonata.jsonata.Jsonata.JNativeFunction object>".to_string()),
            Func::Transform { .. } => Ok("<jsonata.jsonata.Jsonata.JFunction object>".to_string()),
            Func::Next(_) => Ok("<jsonata.jsonata.Jsonata.JLambda object>".to_string()),
            Func::Regex(_) => Ok(v.py_repr()),
        },
        other => Ok(other.py_str()),
    }
}

/// `string_replacer` of a literal (string) pattern; `matched` is group 0.
fn literal_replacer(repl: &str, matched: &str) -> String {
    let r: Vec<char> = repl.chars().collect();
    let mut parts = String::new();
    let mut position = 0;
    while position < r.len() {
        let Some(off) = r[position..].iter().position(|&c| c == '$') else {
            parts.extend(&r[position..]);
            break;
        };
        let index = position + off;
        parts.extend(&r[position..index]);
        position = index + 1;
        if position < r.len() {
            match r[position] {
                '$' => {
                    parts.push('$');
                    position += 1;
                }
                '0' => {
                    parts.push_str(matched);
                    position += 1;
                }
                // A literal pattern has no groups: any other group number is out of range.
                _ => parts.push('$'),
            }
        } else {
            parts.push('$');
        }
    }
    parts
}

pub(super) fn replace(ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (string, pattern, replacement, limit) =
        (arg(args, 0), arg(args, 1), arg(args, 2), arg(args, 3));
    reject_null(&[string, pattern])?;
    if string.is_undef() || pattern.is_undef() {
        return Ok(JV::Undef);
    }
    if let JV::Str(p) = pattern {
        if p.is_empty() {
            return Err(JErr::code(
                "Second argument of replace function cannot be an empty string",
                0,
            ));
        }
    }
    if matches!(limit, JV::Null) {
        // `limit < 0` with `NULL_VALUE`.
        return Err(JErr::type_error(
            "'<' not supported between instances of 'NullValue' and 'int'",
        ));
    }
    if limit.is_number()
        && crate::value::num_cmp(limit, &JV::Int(0)) == Some(std::cmp::Ordering::Less)
    {
        return Err(JErr::code(
            "Fourth argument of replace function must evaluate to a positive number",
            0,
        ));
    }
    let JV::Str(text) = string else {
        return Err(no_attribute(string, "find"));
    };
    match pattern {
        JV::Str(p) => {
            let repl = match replacement {
                JV::Str(r) => r.to_string(),
                other => replacement_str(other)?,
            };
            let is_str = matches!(replacement, JV::Str(_));
            let mut out = String::new();
            let mut position = 0;
            let mut count = 0i64;
            loop {
                if !limit.is_undef()
                    && crate::value::num_cmp(&JV::Int(count), limit)
                        != Some(std::cmp::Ordering::Less)
                {
                    out.push_str(&text[position..]);
                    break;
                }
                let Some(off) = text[position..].find(&**p) else {
                    out.push_str(&text[position..]);
                    break;
                };
                let index = position + off;
                out.push_str(&text[position..index]);
                if is_str {
                    out.push_str(&literal_replacer(&repl, p));
                } else {
                    out.push_str(&repl);
                }
                position = index + p.len();
                count += 1;
            }
            Ok(JV::string(out))
        }
        _ => {
            let Some(re) = regex_of(pattern) else {
                return Err(no_attribute(pattern, "sub"));
            };
            if limit.is_undef() {
                if let JV::Str(r) = replacement {
                    return Ok(match safe_sub(re, r, text, 0)? {
                        Some(s) => JV::string(s),
                        None => JV::Undef,
                    });
                }
                // Function replacement.
                let mut out = String::new();
                let mut last = 0;
                for spans in re.find_iter(text)? {
                    let (s, e) = spans[0].unwrap_or((last, last));
                    out.push_str(&text[last..s]);
                    let mut m = new_obj_map();
                    m.insert(Arc::from("match"), group_text(text, &spans, 0));
                    let groups = (0..spans.len())
                        .map(|g| group_text(text, &spans, g))
                        .collect();
                    m.insert(Arc::from("groups"), JV::list(groups));
                    let res = ev.func_apply(replacement, vec![JV::obj(m)])?;
                    match res {
                        JV::Str(r) => out.push_str(&r),
                        _ => return Err(JErr::code("D3012", -1)),
                    }
                    last = e;
                }
                out.push_str(&text[last..]);
                return Ok(JV::string(out));
            }
            let repl = replacement_str(replacement)?;
            let mut result: JV = string.clone();
            let mut count = 0i64;
            while crate::value::num_cmp(&JV::Int(count), limit) == Some(std::cmp::Ordering::Less) {
                let JV::Str(cur) = &result else {
                    return Err(JErr::type_error(
                        "expected string or bytes-like object, got 'NoneType'",
                    ));
                };
                result = match safe_sub(re, &repl, cur, 1)? {
                    Some(s) => JV::string(s),
                    None => JV::Undef,
                };
                count += 1;
            }
            Ok(result)
        }
    }
}

pub(super) fn split(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (string, pattern, limit) = (arg(args, 0), arg(args, 1), arg(args, 2));
    reject_null(&[string, pattern])?;
    if string.is_undef() || pattern.is_undef() {
        return Ok(JV::Undef);
    }
    let lim = if limit.is_undef() {
        None
    } else {
        Some(super::py_int_i64(limit)?)
    };
    if let Some(l) = lim {
        if l < 0 {
            return Err(JErr::new("D3020", -1, string.arg(), None, None));
        }
        if l == 0 {
            return Ok(JV::list(Vec::new()));
        }
    }
    let JV::Str(text) = string else {
        return Err(no_attribute(string, "split"));
    };
    let mut result: Vec<JV> = match pattern {
        JV::Str(sep) => {
            if sep.is_empty() {
                let max = lim.unwrap_or(i64::MAX);
                text.chars()
                    .take(usize::try_from(max).unwrap_or(usize::MAX))
                    .map(|c| JV::string(c.to_string()))
                    .collect()
            } else {
                text.split(&**sep).map(JV::str).collect()
            }
        }
        _ => {
            let Some(re) = regex_of(pattern) else {
                return Err(no_attribute(pattern, "split"));
            };
            let mut out = Vec::new();
            let mut last = 0;
            for spans in re.find_iter(text)? {
                let (s, e) = spans[0].unwrap_or((last, last));
                out.push(JV::str(&text[last..s]));
                for g in 1..spans.len() {
                    out.push(group_text(text, &spans, g));
                }
                last = e;
            }
            out.push(JV::str(&text[last..]));
            out
        }
    };
    if let Some(l) = lim {
        if (l as u64) < result.len() as u64 {
            result.truncate(l as usize);
        }
    }
    Ok(JV::list(result))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn templates() {
        let re = JRegex::compile("(a)(b)?", false, false).unwrap();
        assert_eq!(sub_template(&re, r"[\1|\2]", "ac", 0).unwrap(), "[a|]c");
        assert_eq!(sub_template(&re, r"\g<1>\n", "a", 0).unwrap(), "a\n");
        let e = sub_template(&re, r"\q", "a", 0).unwrap_err();
        assert_eq!(e.message, "bad escape \\q at position 0");
        let e = sub_template(&re, r"\g<3>", "a", 0).unwrap_err();
        assert_eq!(e.message, "invalid group reference 3 at position 3");
    }

    #[test]
    fn safe_replacement_retries() {
        let re = JRegex::compile("(a)", false, false).unwrap();
        assert_eq!(safe_sub(&re, "$12", "a", 0).unwrap().unwrap(), "a2");
        assert_eq!(safe_sub(&re, "$$1", "a", 0).unwrap().unwrap(), "$a");
        assert_eq!(literal_replacer("x$0y$$z$1", "M"), "xMy$z$1");
    }
}
