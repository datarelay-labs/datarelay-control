//! Python-exact translation for patterns that use IGNORECASE or ASCII.
//!
//! The legacy translator (`translate` in `lib.rs`) rewrites Python syntax
//! token by token and leaves case-insensitive matching to `fancy_regex`, whose
//! Unicode simple case folding differs from CPython's `sre`. Patterns that turn
//! on IGNORECASE (the `ignore_case` flag, `(?i)` or `(?i:...)`) or ASCII
//! (`(?a)`, `(?a:...)`) are parsed here following CPython 3.12's
//! `re._parser`/`re._compiler` and emitted with every case-insensitive literal
//! and character set expanded into the explicit set of code points `sre`
//! accepts:
//!
//! * literal `p`: `{c : lower(c) ∈ {lower(p)} ∪ _EXTRA_CASES[lower(p)]}` when
//!   `p` is cased, else `{p}` (`LITERAL_UNI_IGNORE` / `IN_UNI_IGNORE`);
//! * character set: `_optimize_charset` with `fixup=lower`, then
//!   `{c : charset(lower(c))}` when the set has cased items (`IN_UNI_IGNORE`),
//!   including `RANGE_UNI_IGNORE` (lower *or upper* of the character in range).
//!   Set items outside the BMP follow the corrected `_optimize_charset` of
//!   CPython 3.12.8+ and 3.13.1+ (gh-126505, python/cpython#126557): a
//!   non-BMP literal is lowered like any other literal (earlier 3.12 releases,
//!   such as Ubuntu 24.04's 3.12.3, kept the original literal, so an
//!   upper-case non-BMP literal in a multi-item set never matched), and with
//!   the ASCII flag a range reaching beyond the BMP is a plain range on the
//!   ASCII-lowered character instead of `RANGE_UNI_IGNORE`;
//! * back-reference: per-character `lower()` equality (`GROUPREF_UNI_IGNORE`),
//!   via the matcher installed into `fancy_regex`.
//!
//! The output never enables `fancy_regex`'s own case-insensitive mode except
//! around a back-reference, and never uses its `m`/`s`/`x` flags globally: each
//! flag-dependent atom carries its own scoped flags, and VERBOSE whitespace and
//! comments are removed here (Python keeps whitespace inside sets literal).

use std::collections::HashMap;
use std::fmt::Write as _;

use crate::pycase::{self, Category, CpSet, MAX_CP};
use crate::{Flags, RegexError};

/// Whether `pattern` needs the Python-exact translation: IGNORECASE (from
/// `flags` or any inline flag group) or the ASCII flag appears anywhere.
pub(crate) fn needed(pattern: &str, flags: Flags) -> bool {
    if flags.ignore_case {
        return true;
    }
    let chars: Vec<char> = pattern.chars().collect();
    let mut i = 0;
    while i < chars.len() {
        match chars[i] {
            '\\' => i += 2,
            '[' => {
                // Skip the set: a `]` right after `[` or `[^` is literal.
                i += 1;
                if chars.get(i) == Some(&'^') {
                    i += 1;
                }
                if chars.get(i) == Some(&']') {
                    i += 1;
                }
                while i < chars.len() && chars[i] != ']' {
                    i += if chars[i] == '\\' { 2 } else { 1 };
                }
                i += 1;
            }
            '(' if chars.get(i + 1) == Some(&'?') => {
                let mut j = i + 2;
                let mut spec = false;
                while j < chars.len() && "aiLmsuxt-".contains(chars[j]) {
                    spec |= chars[j] == 'i' || chars[j] == 'a';
                    j += 1;
                }
                if spec && matches!(chars.get(j), Some(')' | ':')) {
                    return true;
                }
                i += 2;
            }
            _ => i += 1,
        }
    }
    false
}

/// Translate `pattern` with Python-exact case semantics.
pub(crate) fn translate(pattern: &str, flags: Flags) -> Result<String, RegexError> {
    let mut tx = Translator {
        chars: pattern.chars().collect(),
        i: 0,
        out: String::with_capacity(pattern.len() * 4),
        fl: Fl {
            ic: flags.ignore_case,
            ascii: false,
            ml: flags.multiline,
            dotall: flags.dot_all,
            verbose: flags.verbose,
        },
        global_unicode: false,
        stack: Vec::new(),
        opened: 0,
        closed: Vec::new(),
        names: HashMap::new(),
        last: Last::Nothing,
        at_start: true,
    };
    tx.run()?;
    Ok(tx.out)
}

fn err(msg: impl Into<String>) -> RegexError {
    RegexError::Invalid(msg.into())
}

/// Flags in effect at a point of the pattern.
#[derive(Debug, Clone, Copy)]
struct Fl {
    ic: bool,
    ascii: bool,
    ml: bool,
    dotall: bool,
    verbose: bool,
}

/// What the previous item was (for "nothing to repeat" / "multiple repeat").
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Last {
    Nothing,
    Atom,
    Anchor,
    Repeat,
}

#[derive(Debug)]
struct Frame {
    /// Flags outside the group, restored at `)`.
    outer: Fl,
    /// Capture group number, if the group captures.
    group: Option<usize>,
    /// Conditional group (`(?(id)yes|no)`): number of `|` seen so far.
    conditional: Option<usize>,
}

/// One escape sequence.
enum Esc {
    Lit(u32),
    Cat(Category),
    AtStart,
    AtEnd,
    Boundary,
    NonBoundary,
    GroupRef(usize),
}

/// One item of a character set.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
enum SetItem {
    Lit(u32),
    Range(u32, u32),
    Cat(Category),
}

const WHITESPACE: &str = " \t\n\r\x0b\x0c";

/// `\b` with ASCII (`SRE_AT_BOUNDARY` with `SRE_IS_WORD`).
const ASCII_BOUNDARY: &str =
    r"(?:(?<=[0-9A-Za-z_])(?![0-9A-Za-z_])|(?<![0-9A-Za-z_])(?=[0-9A-Za-z_]))";
/// `\B` with ASCII; like CPython it never matches an empty string.
const ASCII_NON_BOUNDARY: &str = r"(?:(?<=[0-9A-Za-z_])(?=[0-9A-Za-z_])|(?<![0-9A-Za-z_])(?![0-9A-Za-z_])(?:(?<=[\x{0}-\x{10FFFF}])|(?=[\x{0}-\x{10FFFF}])))";

struct Translator {
    chars: Vec<char>,
    i: usize,
    out: String,
    fl: Fl,
    /// The UNICODE flag was given as a global inline flag.
    global_unicode: bool,
    stack: Vec<Frame>,
    /// Number of capture groups opened so far.
    opened: usize,
    /// `closed[n]`: capture group `n` (1-based) has been closed.
    closed: Vec<bool>,
    names: HashMap<String, usize>,
    last: Last,
    /// No item or alternative has been parsed yet (global flags allowed).
    at_start: bool,
}

impl Translator {
    fn peek(&self) -> Option<char> {
        self.chars.get(self.i).copied()
    }

    fn eat(&mut self, c: char) -> bool {
        if self.peek() == Some(c) {
            self.i += 1;
            true
        } else {
            false
        }
    }

    fn item(&mut self, last: Last) {
        self.last = last;
        self.at_start = false;
    }

    fn run(&mut self) -> Result<(), RegexError> {
        loop {
            if self.fl.verbose {
                self.skip_verbose();
            }
            let Some(c) = self.peek() else { break };
            self.i += 1;
            match c {
                '|' => self.alternation()?,
                ')' => self.close_group()?,
                '(' => self.open_group()?,
                '[' => self.char_set()?,
                '\\' => self.escape()?,
                '.' => {
                    self.out
                        .push_str(if self.fl.dotall { "(?s:.)" } else { "(?-s:.)" });
                    self.item(Last::Atom);
                }
                '^' => {
                    self.out
                        .push_str(if self.fl.ml { "(?m:^)" } else { "(?-m:^)" });
                    self.item(Last::Anchor);
                }
                '$' => {
                    self.out.push_str(if self.fl.ml {
                        "(?m:$)"
                    } else {
                        r"(?:\z|(?=\n\z))"
                    });
                    self.item(Last::Anchor);
                }
                '*' | '+' | '?' => {
                    let q = match c {
                        '*' => "*",
                        '+' => "+",
                        _ => "?",
                    };
                    self.repeat(q)?;
                }
                '{' => self.brace()?,
                _ => self.literal(u32::from(c), false),
            }
        }
        if !self.stack.is_empty() {
            return Err(err("missing ), unterminated subpattern"));
        }
        Ok(())
    }

    fn skip_verbose(&mut self) {
        while let Some(c) = self.peek() {
            if WHITESPACE.contains(c) {
                self.i += 1;
            } else if c == '#' {
                while let Some(c) = self.peek() {
                    self.i += 1;
                    if c == '\n' {
                        break;
                    }
                }
            } else {
                break;
            }
        }
    }

    fn alternation(&mut self) -> Result<(), RegexError> {
        if let Some(frame) = self.stack.last_mut()
            && let Some(branches) = frame.conditional.as_mut()
        {
            *branches += 1;
            if *branches > 1 {
                return Err(err("conditional backref with more than two branches"));
            }
        }
        self.out.push('|');
        self.last = Last::Nothing;
        self.at_start = false;
        Ok(())
    }

    fn close_group(&mut self) -> Result<(), RegexError> {
        let Some(frame) = self.stack.pop() else {
            return Err(err("unbalanced parenthesis"));
        };
        if let Some(n) = frame.group {
            self.closed[n] = true;
        }
        self.fl = frame.outer;
        self.out.push(')');
        self.item(Last::Atom);
        Ok(())
    }

    fn push(&mut self, open: &str, group: Option<usize>, inner: Fl) {
        self.out.push_str(open);
        self.stack.push(Frame {
            outer: self.fl,
            group,
            conditional: None,
        });
        self.fl = inner;
        self.last = Last::Nothing;
        self.at_start = false;
    }

    fn new_group(&mut self) -> usize {
        self.opened += 1;
        if self.closed.len() <= self.opened {
            self.closed.resize(self.opened + 1, false);
        }
        self.opened
    }

    fn read_until(&mut self, end: char, what: &str) -> Result<String, RegexError> {
        let mut s = String::new();
        loop {
            match self.peek() {
                None => return Err(err(format!("missing {end}, unterminated {what}"))),
                Some(c) if c == end => {
                    self.i += 1;
                    return Ok(s);
                }
                Some(c) => {
                    s.push(c);
                    self.i += 1;
                }
            }
        }
    }

    fn open_group(&mut self) -> Result<(), RegexError> {
        let fl = self.fl;
        if !self.eat('?') {
            let n = self.new_group();
            self.push("(", Some(n), fl);
            return Ok(());
        }
        let Some(c) = self.peek() else {
            return Err(err("unexpected end of pattern"));
        };
        self.i += 1;
        match c {
            'P' => {
                if self.eat('<') {
                    let name = self.read_until('>', "name")?;
                    check_group_name(&name)?;
                    let n = self.new_group();
                    if self.names.insert(name.clone(), n).is_some() {
                        return Err(err(format!(
                            "redefinition of group name {name:?} as group {n}"
                        )));
                    }
                    self.push(&format!("(?P<{name}>"), Some(n), fl);
                } else if self.eat('=') {
                    let name = self.read_until(')', "name")?;
                    check_group_name(&name)?;
                    let Some(&n) = self.names.get(&name) else {
                        return Err(err(format!("unknown group name {name:?}")));
                    };
                    self.group_ref(n)?;
                } else {
                    let next = self.peek().map(String::from).unwrap_or_default();
                    return Err(err(format!("unknown extension ?P{next}")));
                }
            }
            ':' => self.push("(?:", None, fl),
            '#' => {
                self.read_until(')', "comment")?;
            }
            '=' => self.push("(?=", None, fl),
            '!' => self.push("(?!", None, fl),
            '<' => match self.peek() {
                Some('=') => {
                    self.i += 1;
                    self.push("(?<=", None, fl);
                }
                Some('!') => {
                    self.i += 1;
                    self.push("(?<!", None, fl);
                }
                other => {
                    let next = other.map(String::from).unwrap_or_default();
                    return Err(err(format!("unknown extension ?<{next}")));
                }
            },
            '>' => self.push("(?>", None, fl),
            '(' => self.conditional()?,
            c if "aiLmsux-".contains(c) => self.flags_group(c)?,
            other => return Err(err(format!("unknown extension ?{other}"))),
        }
        Ok(())
    }

    fn conditional(&mut self) -> Result<(), RegexError> {
        let name = self.read_until(')', "name")?;
        let n = if let Some(&n) = self.names.get(&name) {
            n
        } else if !name.is_empty() && name.chars().all(|c| c.is_ascii_digit()) {
            let n: usize = name
                .parse()
                .map_err(|_| err(format!("invalid group reference {name}")))?;
            if n == 0 || n > self.opened {
                return Err(err(format!("invalid group reference {n}")));
            }
            n
        } else if is_identifier(&name) {
            return Err(err(format!("unknown group name {name:?}")));
        } else {
            return Err(err(format!("bad character in group name {name:?}")));
        };
        let fl = self.fl;
        self.push(&format!("(?({n})"), None, fl);
        if let Some(frame) = self.stack.last_mut() {
            frame.conditional = Some(0);
        }
        Ok(())
    }

    /// `(?aiLmsux)` / `(?aiLmsux-imsx:...)` (CPython `_parse_flags`).
    fn flags_group(&mut self, first: char) -> Result<(), RegexError> {
        let mut add = String::new();
        let mut char = Some(first);
        if first != '-' {
            loop {
                let c = char.unwrap_or(')');
                if c == 'L' {
                    return Err(err(
                        "bad inline flags: cannot use 'L' flag with a str pattern",
                    ));
                }
                add.push(c);
                if add.contains('a') && add.contains('u') {
                    return Err(err(
                        "bad inline flags: flags 'a', 'u' and 'L' are incompatible",
                    ));
                }
                char = self.peek();
                self.i += 1;
                match char {
                    None => return Err(err("missing -, : or )")),
                    Some(')' | '-' | ':') => break,
                    Some(c) if "aimsux".contains(c) || c == 'L' => {}
                    Some(c) if c.is_alphabetic() => return Err(err("unknown flag")),
                    Some(_) => return Err(err("missing -, : or )")),
                }
            }
        }
        if char == Some(')') {
            return self.global_flags(&add);
        }
        let mut del = String::new();
        if char == Some('-') {
            char = self.peek();
            self.i += 1;
            match char {
                None => return Err(err("missing flag")),
                Some(c) if "imsx".contains(c) => {}
                Some('a' | 'u' | 'L') => {
                    return Err(err(
                        "bad inline flags: cannot turn off flags 'a', 'u' and 'L'",
                    ));
                }
                Some(c) if c.is_alphabetic() => return Err(err("unknown flag")),
                Some(_) => return Err(err("missing flag")),
            }
            loop {
                let c = char.unwrap_or(':');
                if "auL".contains(c) {
                    return Err(err(
                        "bad inline flags: cannot turn off flags 'a', 'u' and 'L'",
                    ));
                }
                del.push(c);
                char = self.peek();
                self.i += 1;
                match char {
                    None => return Err(err("missing :")),
                    Some(':') => break,
                    Some(c) if "aimsuxL".contains(c) => {}
                    Some(c) if c.is_alphabetic() => return Err(err("unknown flag")),
                    Some(_) => return Err(err("missing :")),
                }
            }
        }
        if add.chars().any(|c| del.contains(c)) {
            return Err(err("bad inline flags: flag turned on and off"));
        }
        let mut inner = self.fl;
        if add.contains('a') {
            inner.ascii = true;
        }
        if add.contains('u') {
            inner.ascii = false;
        }
        for (set, on) in [(&add, true), (&del, false)] {
            for c in set.chars() {
                match c {
                    'i' => inner.ic = on,
                    'm' => inner.ml = on,
                    's' => inner.dotall = on,
                    'x' => inner.verbose = on,
                    _ => {}
                }
            }
        }
        self.push("(?:", None, inner);
        Ok(())
    }

    fn global_flags(&mut self, add: &str) -> Result<(), RegexError> {
        if !self.at_start || !self.stack.is_empty() {
            return Err(err("global flags not at the start of the expression"));
        }
        for c in add.chars() {
            match c {
                'i' => self.fl.ic = true,
                'm' => self.fl.ml = true,
                's' => self.fl.dotall = true,
                'x' => self.fl.verbose = true,
                'a' => self.fl.ascii = true,
                'u' => self.global_unicode = true,
                _ => {}
            }
        }
        if self.fl.ascii && self.global_unicode {
            return Err(err("ASCII and UNICODE flags are incompatible"));
        }
        Ok(())
    }

    fn repeat(&mut self, quantifier: &str) -> Result<(), RegexError> {
        match self.last {
            Last::Nothing | Last::Anchor => return Err(err("nothing to repeat")),
            Last::Repeat => return Err(err("multiple repeat")),
            Last::Atom => {}
        }
        self.out.push_str(quantifier);
        if self.eat('?') {
            self.out.push('?');
        } else if self.eat('+') {
            self.out.push('+');
        }
        self.item(Last::Repeat);
        Ok(())
    }

    /// `{`: a `{m,n}` quantifier, or a literal `{` (CPython rules).
    fn brace(&mut self) -> Result<(), RegexError> {
        let here = self.i;
        if self.peek() == Some('}') {
            self.literal(u32::from('{'), false);
            return Ok(());
        }
        let digits = |tx: &mut Self| {
            let mut s = String::new();
            while let Some(c) = tx.peek().filter(char::is_ascii_digit) {
                s.push(c);
                tx.i += 1;
            }
            s
        };
        let lo = digits(self);
        let hi = if self.eat(',') {
            digits(self)
        } else {
            lo.clone()
        };
        if !self.eat('}') {
            self.i = here;
            self.literal(u32::from('{'), false);
            return Ok(());
        }
        let parse = |s: &str| -> Result<u64, RegexError> {
            s.parse()
                .map_err(|_| err("the repetition number is too large"))
        };
        let min = if lo.is_empty() { 0 } else { parse(&lo)? };
        let max = if hi.is_empty() {
            None
        } else {
            Some(parse(&hi)?)
        };
        if max.is_some_and(|m| m < min) {
            return Err(err("min repeat greater than max repeat"));
        }
        let q = match max {
            Some(m) if m == min && !lo.is_empty() && hi == lo => format!("{{{min}}}"),
            Some(m) => format!("{{{min},{m}}}"),
            None => format!("{{{min},}}"),
        };
        self.repeat(&q)
    }

    fn escape(&mut self) -> Result<(), RegexError> {
        match self.parse_escape(false)? {
            Esc::Lit(c) => self.literal(c, false),
            Esc::Cat(cat) => {
                if self.fl.ascii {
                    emit_set(&mut self.out, &cat.set(true));
                } else {
                    self.out.push_str(match cat {
                        Category::Digit => r"\d",
                        Category::NotDigit => r"\D",
                        Category::Space => r"\s",
                        Category::NotSpace => r"\S",
                        Category::Word => r"\w",
                        Category::NotWord => r"\W",
                    });
                }
                self.item(Last::Atom);
            }
            Esc::AtStart => {
                self.out.push_str(r"\A");
                self.item(Last::Anchor);
            }
            Esc::AtEnd => {
                self.out.push_str(r"\z");
                self.item(Last::Anchor);
            }
            Esc::Boundary => {
                self.out
                    .push_str(if self.fl.ascii { ASCII_BOUNDARY } else { r"\b" });
                self.item(Last::Anchor);
            }
            Esc::NonBoundary => {
                self.out.push_str(if self.fl.ascii {
                    ASCII_NON_BOUNDARY
                } else {
                    r"\B"
                });
                self.item(Last::Anchor);
            }
            Esc::GroupRef(n) => self.group_ref(n)?,
        }
        Ok(())
    }

    fn group_ref(&mut self, n: usize) -> Result<(), RegexError> {
        if n == 0 || n > self.opened {
            return Err(err(format!("invalid group reference {n}")));
        }
        if !self.closed[n] {
            return Err(err("cannot refer to an open group"));
        }
        if self.fl.ic {
            if self.fl.ascii {
                return Err(err(
                    "back-references with IGNORECASE and ASCII are not supported by the data plane",
                ));
            }
            // fancy_regex's case-insensitive back-reference, compared with the
            // Python `lower()` matcher installed by `PyRegex::compile`.
            let _ = write!(self.out, r"(?i:\k<{n}>)");
        } else {
            let _ = write!(self.out, r"(?:\k<{n}>)");
        }
        self.item(Last::Atom);
        Ok(())
    }

    /// Emit a (possibly negated) single-character literal (`LITERAL` /
    /// `NOT_LITERAL` with the current flags).
    fn literal(&mut self, c: u32, negated: bool) {
        let set = literal_set(c, self.fl);
        let set = if negated { set.complement() } else { set };
        emit_set(&mut self.out, &set);
        self.item(Last::Atom);
    }

    fn hex(&mut self, escape: char, digits: usize) -> Result<u32, RegexError> {
        let mut s = String::new();
        while s.len() < digits {
            match self.peek().filter(char::is_ascii_hexdigit) {
                Some(c) => {
                    s.push(c);
                    self.i += 1;
                }
                None => break,
            }
        }
        if s.len() != digits {
            return Err(err(format!("incomplete escape \\{escape}{s}")));
        }
        let v =
            u32::from_str_radix(&s, 16).map_err(|_| err(format!("bad escape \\{escape}{s}")))?;
        if v > MAX_CP {
            return Err(err(format!("bad escape \\{escape}{s}")));
        }
        Ok(v)
    }

    fn octal_digits(&mut self, mut s: String, max: usize) -> String {
        while s.len() < max {
            match self.peek().filter(|c| ('0'..='7').contains(c)) {
                Some(c) => {
                    s.push(c);
                    self.i += 1;
                }
                None => break,
            }
        }
        s
    }

    /// CPython `_escape` (outside sets) / `_class_escape` (inside sets); `self.i`
    /// points after the backslash.
    fn parse_escape(&mut self, in_set: bool) -> Result<Esc, RegexError> {
        let Some(c) = self.peek() else {
            return Err(err("bad escape (end of pattern)"));
        };
        self.i += 1;
        if let Some(cat) = Category::from_escape(c) {
            return Ok(Esc::Cat(cat));
        }
        let simple = match c {
            'a' => Some(0x07),
            'f' => Some(0x0C),
            'n' => Some(0x0A),
            'r' => Some(0x0D),
            't' => Some(0x09),
            'v' => Some(0x0B),
            '\\' => Some(0x5C),
            'b' if in_set => Some(0x08),
            _ => None,
        };
        if let Some(v) = simple {
            return Ok(Esc::Lit(v));
        }
        if !in_set {
            match c {
                'A' => return Ok(Esc::AtStart),
                'Z' => return Ok(Esc::AtEnd),
                'b' => return Ok(Esc::Boundary),
                'B' => return Ok(Esc::NonBoundary),
                _ => {}
            }
        }
        match c {
            'x' => Ok(Esc::Lit(self.hex('x', 2)?)),
            'u' => Ok(Esc::Lit(self.hex('u', 4)?)),
            'U' => Ok(Esc::Lit(self.hex('U', 8)?)),
            'N' => Err(err(
                "named Unicode escapes (\\N{...}) are not supported by the data plane",
            )),
            '0'..='7' if in_set => {
                let s = self.octal_digits(c.to_string(), 3);
                let v = u32::from_str_radix(&s, 8).unwrap_or(0);
                if v > 0o377 {
                    return Err(err(format!(
                        "octal escape value \\{s} outside of range 0-0o377"
                    )));
                }
                Ok(Esc::Lit(v))
            }
            '0' => {
                let s = self.octal_digits("0".into(), 3);
                Ok(Esc::Lit(u32::from_str_radix(&s, 8).unwrap_or(0)))
            }
            '1'..='9' if !in_set => {
                let mut s = c.to_string();
                if let Some(d) = self.peek().filter(char::is_ascii_digit) {
                    s.push(d);
                    self.i += 1;
                    let octal = |x: char| ('0'..='7').contains(&x);
                    if octal(c)
                        && octal(d)
                        && let Some(e) = self.peek().filter(|x| octal(*x))
                    {
                        s.push(e);
                        self.i += 1;
                        let v = u32::from_str_radix(&s, 8).unwrap_or(0);
                        if v > 0o377 {
                            return Err(err(format!(
                                "octal escape value \\{s} outside of range 0-0o377"
                            )));
                        }
                        return Ok(Esc::Lit(v));
                    }
                }
                Ok(Esc::GroupRef(s.parse().unwrap_or(0)))
            }
            c if c.is_ascii_alphanumeric() => Err(err(format!("bad escape \\{c}"))),
            c => Ok(Esc::Lit(u32::from(c))),
        }
    }

    /// A character set `[...]` (CPython `_parse`, then `_compile`).
    fn char_set(&mut self) -> Result<(), RegexError> {
        let negate = self.eat('^');
        let mut items: Vec<SetItem> = Vec::new();
        loop {
            let Some(c) = self.peek() else {
                return Err(err("unterminated character set"));
            };
            self.i += 1;
            if c == ']' && !items.is_empty() {
                break;
            }
            let (first, code1) = self.set_atom(c)?;
            if self.eat('-') {
                let Some(t) = self.peek() else {
                    return Err(err("unterminated character set"));
                };
                self.i += 1;
                if t == ']' {
                    items.push(code1);
                    items.push(SetItem::Lit(u32::from('-')));
                    break;
                }
                let (second, code2) = self.set_atom(t)?;
                let (SetItem::Lit(lo), SetItem::Lit(hi)) = (code1, code2) else {
                    return Err(err(format!("bad character range {first}-{second}")));
                };
                if hi < lo {
                    return Err(err(format!("bad character range {first}-{second}")));
                }
                items.push(SetItem::Range(lo, hi));
            } else {
                items.push(code1);
            }
        }
        // `_uniq`
        let mut uniq: Vec<SetItem> = Vec::with_capacity(items.len());
        for item in items {
            if !uniq.contains(&item) {
                uniq.push(item);
            }
        }
        if let [SetItem::Lit(c)] = uniq.as_slice() {
            self.literal(*c, negate);
            return Ok(());
        }
        let set = set_members(&uniq, negate, self.fl);
        emit_set(&mut self.out, &set);
        self.item(Last::Atom);
        Ok(())
    }

    /// One set member: `(source text for messages, item)`.
    fn set_atom(&mut self, c: char) -> Result<(String, SetItem), RegexError> {
        if c != '\\' {
            return Ok((c.to_string(), SetItem::Lit(u32::from(c))));
        }
        let start = self.i - 1;
        let item = match self.parse_escape(true)? {
            Esc::Lit(v) => SetItem::Lit(v),
            Esc::Cat(cat) => SetItem::Cat(cat),
            _ => unreachable!("only literals and categories inside sets"),
        };
        let text: String = self.chars[start..self.i].iter().collect();
        Ok((text, item))
    }
}

fn is_identifier(name: &str) -> bool {
    let mut chars = name.chars();
    chars.next().is_some_and(|c| c == '_' || c.is_alphabetic())
        && chars.all(|c| c == '_' || c.is_alphanumeric())
}

fn check_group_name(name: &str) -> Result<(), RegexError> {
    if name.is_empty() {
        return Err(err("missing group name"));
    }
    if !is_identifier(name) {
        return Err(err(format!("bad character in group name {name:?}")));
    }
    Ok(())
}

/// Code points a single literal matches with flags `fl` (`_compile` LITERAL).
fn literal_set(c: u32, fl: Fl) -> CpSet {
    if !fl.ic {
        return CpSet::single(c);
    }
    if fl.ascii {
        if !pycase::ascii_is_cased(c) {
            return CpSet::single(c);
        }
        let lo = pycase::ascii_lower(c);
        return CpSet::from_ranges(vec![(lo, lo), (lo - 32, lo - 32)]);
    }
    if !pycase::is_cased(c) {
        return CpSet::single(c);
    }
    let lo = pycase::lower(c);
    let mut ranges: Vec<(u32, u32)> = pycase::lower_preimage_of(lo)
        .iter()
        .map(|&x| (x, x))
        .collect();
    for &extra in pycase::extra_cases(lo) {
        ranges.extend(pycase::lower_preimage_of(extra).iter().map(|&x| (x, x)));
    }
    CpSet::from_ranges(ranges)
}

/// Code points a character set (`IN`) matches with flags `fl`
/// (`_optimize_charset` + `IN` / `IN_UNI_IGNORE` / `IN_IGNORE`).
fn set_members(items: &[SetItem], negate: bool, fl: Fl) -> CpSet {
    let mut ranges: Vec<(u32, u32)> = Vec::new();
    let mut extra = CpSet::new();
    if !fl.ic {
        for item in items {
            match *item {
                SetItem::Lit(c) => ranges.push((c, c)),
                SetItem::Range(lo, hi) => ranges.push((lo, hi)),
                SetItem::Cat(cat) => extra = extra.union(&cat.set(fl.ascii)),
            }
        }
        let set = CpSet::from_ranges(ranges).union(&extra);
        return if negate { set.complement() } else { set };
    }
    let fixup = |c: u32| {
        if fl.ascii {
            pycase::ascii_lower(c)
        } else {
            pycase::lower(c)
        }
    };
    let is_cased = |c: u32| {
        if fl.ascii {
            pycase::ascii_is_cased(c)
        } else {
            pycase::is_cased(c)
        }
    };
    let mut hascased = false;
    // Lowered BMP members (sre's charmap); fixes are added afterwards.
    let mut charmap: Vec<(u32, u32)> = Vec::new();
    for item in items {
        match *item {
            SetItem::Lit(av) => {
                // gh-126505: the *lowered* literal goes to the charmap, or to
                // the tail when it is outside the BMP (lowering never crosses
                // the BMP boundary), and `hascased` follows the lowered literal.
                let lo = fixup(av);
                if lo >= 0x1_0000 {
                    ranges.push((lo, lo));
                } else {
                    charmap.push((lo, lo));
                }
                hascased |= is_cased(lo);
            }
            SetItem::Range(lo, hi) => {
                let bmp_hi = hi.min(0xFFFF);
                if lo <= bmp_hi {
                    let image = if fl.ascii {
                        pycase::ascii_lower_image_of_range(lo, bmp_hi)
                    } else {
                        pycase::lower_image_of_range(lo, bmp_hi)
                    };
                    charmap.extend_from_slice(image.ranges());
                }
                if hi >= 0x1_0000 {
                    // Unicode: RANGE_UNI_IGNORE, the lowered character in range
                    // or its uppercase in range. ASCII (gh-126505): a plain
                    // RANGE on the ASCII-lowered character.
                    ranges.push((lo, hi));
                    if !fl.ascii {
                        extra = extra.union(&pycase::upper_preimage_of_range(lo, hi));
                    }
                    hascased = true;
                } else if !hascased {
                    hascased = if fl.ascii {
                        pycase::range_has_ascii_cased(lo, hi)
                    } else {
                        pycase::range_has_cased(lo, hi)
                    };
                }
            }
            SetItem::Cat(cat) => extra = extra.union(&cat.set(fl.ascii)),
        }
    }
    let mut charmap = CpSet::from_ranges(charmap);
    if !fl.ascii {
        let fixes: Vec<(u32, u32)> = crate::pycase_tables::EXTRA_CASES
            .iter()
            .filter(|(k, _)| charmap.contains(*k))
            .flat_map(|(_, vs)| vs.iter().map(|&v| (v, v)))
            .collect();
        charmap = charmap.union(&CpSet::from_ranges(fixes));
    }
    let tested = charmap.union(&CpSet::from_ranges(ranges)).union(&extra);
    let tested = if negate { tested.complement() } else { tested };
    if !hascased {
        return tested;
    }
    if fl.ascii {
        pycase::ascii_lower_preimage(&tested)
    } else {
        pycase::lower_preimage(&tested)
    }
}

fn push_cp(out: &mut String, c: u32) {
    if c < 128 && (c as u8).is_ascii_alphanumeric() {
        out.push(char::from(c as u8));
    } else {
        let _ = write!(out, r"\x{{{c:X}}}");
    }
}

/// Emit `set` as one atom (a single character or a character class).
fn emit_set(out: &mut String, set: &CpSet) {
    let surrogates = CpSet::from_ranges(vec![(0xD800, 0xDFFF)]);
    let set = set.difference(&surrogates);
    match set.ranges() {
        [] => out.push_str(r"[^\x{0}-\x{10FFFF}]"),
        [(lo, hi)] if lo == hi => push_cp(out, *lo),
        ranges => {
            out.push('[');
            for &(lo, hi) in ranges {
                push_cp(out, lo);
                if hi != lo {
                    if hi > lo + 1 {
                        out.push('-');
                    }
                    push_cp(out, hi);
                }
            }
            out.push(']');
        }
    }
}
