//! Function signatures (port of `jsonata.signature`).
//!
//! The reference implementation compiles a signature into a Python regular
//! expression over one-letter argument type symbols and validates calls with
//! `fullmatch`. The patterns only ever consist of character classes with
//! `?`/`+` quantifiers, so a small backtracking matcher reproduces the group
//! assignment of Python's engine exactly.

use crate::error::{JErr, JResult};
use crate::value::JV;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Mode {
    Greedy,
    Lazy,
    Possessive,
}

#[derive(Debug, Clone)]
struct Param {
    /// Python regex text (for `?` detection and context matching).
    regex: String,
    class: Vec<char>,
    min: usize,
    max: usize,
    mode: Mode,
    typ: Option<String>,
    context: bool,
    subtype: Option<String>,
}

#[derive(Debug)]
pub(crate) struct Signature {
    params: Vec<Param>,
    pub function_name: Option<String>,
}

fn new_param(regex: &str, typ: String) -> Param {
    Param {
        regex: regex.to_string(),
        class: Vec::new(),
        min: 1,
        max: 1,
        mode: Mode::Greedy,
        typ: Some(typ),
        context: false,
        subtype: None,
    }
}

fn find_closing_bracket(chars: &[char], start: usize, open: char, close: char) -> JResult<usize> {
    let mut depth = 1;
    let mut position = start;
    while position < chars.len() {
        position += 1;
        let symbol = *chars.get(position).ok_or_else(crate::lexer::index_error)?;
        if symbol == close {
            depth -= 1;
            if depth == 0 {
                break;
            }
        } else if symbol == open {
            depth += 1;
        }
    }
    Ok(position)
}

/// Parse a Python regex fragment `[...]` or a literal char followed by quantifiers.
fn compile_param(p: &mut Param) -> JResult<()> {
    let chars: Vec<char> = p.regex.chars().collect();
    let mut i = 0;
    let mut class = Vec::new();
    if chars.first() == Some(&'[') {
        i = 1;
        let mut members = Vec::new();
        while i < chars.len() && chars[i] != ']' {
            members.push(chars[i]);
            i += 1;
        }
        if i >= chars.len() {
            return Err(JErr::py("error", "unterminated character set"));
        }
        i += 1;
        let mut j = 0;
        while j < members.len() {
            if j + 2 < members.len() && members[j + 1] == '-' {
                let (a, b) = (members[j], members[j + 2]);
                if a > b {
                    return Err(JErr::py("error", format!("bad character range {a}-{b}")));
                }
                for c in a..=b {
                    class.push(c);
                }
                j += 3;
            } else {
                class.push(members[j]);
                j += 1;
            }
        }
    } else if let Some(c) = chars.first() {
        class.push(*c);
        i = 1;
    }
    let quant: String = chars[i..].iter().collect();
    let (min, max, mode) = match quant.as_str() {
        "" => (1, 1, Mode::Greedy),
        "?" => (0, 1, Mode::Greedy),
        "+" => (1, usize::MAX, Mode::Greedy),
        "??" => (0, 1, Mode::Lazy),
        "+?" => (1, usize::MAX, Mode::Lazy),
        "?+" => (0, 1, Mode::Possessive),
        "++" => (1, usize::MAX, Mode::Possessive),
        _ => return Err(JErr::py("error", "multiple repeat")),
    };
    p.class = class;
    p.min = min;
    p.max = max;
    p.mode = mode;
    Ok(())
}

impl Signature {
    pub fn parse(signature: &str, function_name: Option<&str>) -> JResult<Self> {
        let chars: Vec<char> = signature.chars().collect();
        let mut params: Vec<Param> = Vec::new();
        // `_param` (being built) and `_prev_param` (last pushed, or the initial empty param).
        let mut position = 1;
        let type_error =
            || JErr::type_error("unsupported operand type(s) for +=: 'NoneType' and 'str'");
        while position < chars.len() {
            let symbol = chars[position];
            if symbol == ':' {
                break;
            }
            match symbol {
                's' | 'n' | 'b' | 'l' | 'o' => {
                    params.push(new_param(&format!("[{symbol}m]"), symbol.to_string()))
                }
                'a' => params.push(new_param("[asnblfom]", "a".into())),
                'f' => params.push(new_param("f", "f".into())),
                'j' => params.push(new_param("[asnblom]", "j".into())),
                'x' => params.push(new_param("[asnblfom]", "x".into())),
                '-' => match params.last_mut() {
                    Some(p) => {
                        p.context = true;
                        p.regex.push('?');
                    }
                    None => return Err(type_error()),
                },
                '?' | '+' => match params.last_mut() {
                    Some(p) => p.regex.push(symbol),
                    None => return Err(type_error()),
                },
                '(' => {
                    let end = find_closing_bracket(&chars, position, '(', ')')?;
                    let choice: String = chars[position + 1..end.min(chars.len())].iter().collect();
                    if choice.contains('<') {
                        return Err(JErr::py(
                            "RuntimeError",
                            "Choice groups containing parameterized types are not supported",
                        ));
                    }
                    params.push(new_param(&format!("[{choice}m]"), format!("({choice})")));
                    position = end;
                }
                '<' => {
                    let ok = params
                        .last()
                        .and_then(|p| p.typ.as_deref())
                        .is_some_and(|t| t == "a" || t == "f");
                    if !ok {
                        return Err(JErr::py(
                            "RuntimeError",
                            "Type parameters can only be applied to functions and arrays",
                        ));
                    }
                    let end = find_closing_bracket(&chars, position, '<', '>')?;
                    let sub: String = chars[position + 1..end.min(chars.len())].iter().collect();
                    if let Some(p) = params.last_mut() {
                        p.subtype = Some(sub);
                    }
                    position = end;
                }
                _ => {}
            }
            position += 1;
        }
        for p in &mut params {
            compile_param(p)?;
        }
        Ok(Self {
            params,
            function_name: function_name.map(str::to_string),
        })
    }

    pub fn min_number_of_args(&self) -> usize {
        self.params
            .iter()
            .filter(|p| !p.regex.contains('?'))
            .count()
    }

    /// First match of the params `from..` against `sig` in backtracking order.
    fn match_from(
        &self,
        upto: usize,
        sig: &[char],
        i: usize,
        pos: usize,
        full: bool,
        caps: &mut Vec<(usize, usize)>,
    ) -> Option<usize> {
        if i == upto {
            return if !full || pos == sig.len() {
                Some(pos)
            } else {
                None
            };
        }
        let p = &self.params[i];
        let mut run = 0;
        while pos + run < sig.len() && run < p.max && p.class.contains(&sig[pos + run]) {
            run += 1;
        }
        if run < p.min {
            return None;
        }
        let options: Vec<usize> = match p.mode {
            Mode::Greedy => (p.min..=run).rev().collect(),
            Mode::Lazy => (p.min..=run).collect(),
            Mode::Possessive => vec![run],
        };
        for k in options {
            caps[i] = (pos, pos + k);
            if let Some(end) = self.match_from(upto, sig, i + 1, pos + k, full, caps) {
                return Some(end);
            }
        }
        None
    }

    /// `Signature.validate`.
    pub fn validate(&self, args: &[JV], context: &JV) -> JResult<Vec<JV>> {
        let sig: Vec<char> = args.iter().map(symbol).collect();
        let mut caps = vec![(0, 0); self.params.len()];
        if self
            .match_from(self.params.len(), &sig, 0, 0, true, &mut caps)
            .is_none()
        {
            return Err(self.validation_error(&sig));
        }
        let mut validated = Vec::with_capacity(self.params.len());
        let mut arg_index = 0usize;
        for (index, param) in self.params.iter().enumerate() {
            let get = |i: usize| args.get(i).cloned().unwrap_or(JV::Undef);
            let (s, e) = caps[index];
            let matched: &[char] = &sig[s..e];
            if matched.is_empty() {
                if param.context {
                    let ok = param.class.contains(&symbol(context));
                    if ok {
                        validated.push(context.clone());
                    } else {
                        return Err(JErr::new(
                            "T0411",
                            -1,
                            context.arg(),
                            Some((arg_index + 1).to_string()),
                            None,
                        ));
                    }
                } else {
                    validated.push(get(arg_index));
                    arg_index += 1;
                }
                continue;
            }
            let matched_str: String = matched.iter().collect();
            for single in matched {
                if param.typ.as_deref() == Some("a") {
                    let arg = if *single == 'm' {
                        JV::Undef
                    } else {
                        let arg = get(arg_index);
                        let mut array_ok = true;
                        if let Some(sub) = &param.subtype {
                            if *single != 'a' && matched_str != *sub {
                                array_ok = false;
                            } else if *single == 'a' {
                                let items = arg.items();
                                if !items.is_empty() {
                                    let item_type = symbol(&items[0]);
                                    if !sub.starts_with(item_type)
                                        || items.iter().any(|o| symbol(o) != item_type)
                                    {
                                        array_ok = false;
                                    }
                                }
                            }
                        }
                        if !array_ok {
                            return Err(JErr::new(
                                "T0412",
                                -1,
                                Some((arg_index + 1).to_string()),
                                self.function_name.clone(),
                                param.subtype.clone(),
                            ));
                        }
                        if *single != 'a' {
                            JV::list(vec![arg])
                        } else {
                            arg
                        }
                    };
                    validated.push(arg);
                } else {
                    validated.push(get(arg_index));
                }
                arg_index += 1;
            }
        }
        Ok(validated)
    }

    fn validation_error(&self, sig: &[char]) -> JErr {
        let mut good_to = 0usize;
        for upto in 1..=self.params.len() {
            let mut caps = vec![(0, 0); self.params.len()];
            match self.match_from(upto, sig, 0, 0, false, &mut caps) {
                None => break,
                Some(end) => good_to = end,
            }
        }
        JErr::with1("T0410", -1, (good_to + 1).to_string())
    }
}

/// `Signature.get_symbol`.
pub(crate) fn symbol(v: &JV) -> char {
    match v {
        JV::Undef | JV::Null => 'm',
        JV::Func(_) => 'f',
        JV::Str(_) => 's',
        JV::Bool(_) => 'b',
        JV::Int(_) | JV::Big(_) | JV::Float(_) => 'n',
        JV::Arr(_) => 'a',
        JV::Obj(_) => 'o',
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_like_python() {
        let s = Signature::parse("<s-nn?:s>", Some("substring")).unwrap();
        let out = s
            .validate(&[JV::str("abc"), JV::Int(1)], &JV::Undef)
            .unwrap();
        assert_eq!(out.len(), 3);
        let out = s.validate(&[JV::Int(1)], &JV::str("ctx")).unwrap();
        assert!(matches!(&out[0], JV::Str(x) if &**x == "ctx"));
        let err = s
            .validate(&[JV::str("a"), JV::str("b")], &JV::Undef)
            .unwrap_err();
        assert_eq!(err.code, "T0410");
        assert_eq!(err.current.as_deref(), Some("2"));
        let sum = Signature::parse("<a<n>:n>", Some("sum")).unwrap();
        let err = sum
            .validate(&[JV::list(vec![JV::str("a")])], &JV::Undef)
            .unwrap_err();
        assert_eq!(
            err.message,
            "Argument 1 of Object sum must be an array of n"
        );
        let wrapped = sum.validate(&[JV::Int(5)], &JV::Undef).unwrap();
        assert_eq!(wrapped[0].items().len(), 1);
        assert_eq!(
            Signature::parse("<s-ns?:s>", None)
                .unwrap()
                .min_number_of_args(),
            1
        );
    }
}
