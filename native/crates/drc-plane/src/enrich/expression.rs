//! Sandboxed calculated expressions and Conditional-rule `when` clauses.
//!
//! Two evaluation paths exist, as they always have:
//!
//! * the *function path* rewrites `concat(...)`, `upper(...)`, ... calls
//!   innermost-first into literals and reads the remaining literal;
//! * the *operator path* tokenizes and parses comparisons, arithmetic,
//!   boolean logic, the ternary operator, `.includes()` and function calls
//!   into a small AST.
//!
//! Every message, coercion and numeric rule matches the former Python
//! implementation. Deeply nested input fails with `RecursionError`, as it did
//! when Python's recursion limit was reached.

use std::cmp::Ordering;

use drc_core::{Map, Value, pystr};

use super::fields::resolve_field;
use super::num::{self, Num};
use super::pyobj::{
    self, as_scalar, as_text, coerce_str, parse_float, parse_int, py_eq, py_repr, py_str,
};
use super::{Host, Raise, datetime};

/// The syntax summary shown in validation messages.
pub const SUPPORTED_EXPRESSION_SYNTAX: &str = "field names, numbers, 'text', + - * / %, == != === !== > >= < <=, && ||, \
     condition ? a : b, field.includes('x'), concat/upper/lower/coalesce/now_utc and {{ field }}";

const FUNCTION_NAMES: [&str; 5] = ["concat", "upper", "lower", "coalesce", "now_utc"];

/// Nesting budget, in interpreter frames, before `RecursionError` (Python's
/// default recursion limit minus the frames of the surrounding call stack).
const FRAME_BUDGET: usize = 940;

/// Why an expression could not be evaluated.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Fail {
    /// `ExpressionEvaluationError` with its message (reported as a warning).
    Expr(String),
    /// Any other exception, which aborts the stage.
    Raise(Raise),
}

impl From<Raise> for Fail {
    fn from(err: Raise) -> Self {
        Self::Raise(err)
    }
}

type EResult<T> = Result<T, Fail>;

fn expr_err<T>(message: impl Into<String>) -> EResult<T> {
    Err(Fail::Expr(message.into()))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Kind {
    Num,
    Str,
    Ident,
    Op,
}

#[derive(Debug, Clone)]
struct Token {
    kind: Kind,
    text: String,
}

const MULTI_OPS: [&str; 8] = ["===", "!==", "==", "!=", ">=", "<=", "&&", "||"];
const SINGLE_OPS: &str = "<>+-*/%!?:(),";

fn is_decimal(c: char) -> bool {
    pyobj::decimal_value(c).is_some()
}

fn starts_with_at(chars: &[char], at: usize, pat: &str) -> bool {
    (at..)
        .zip(pat.chars())
        .all(|(i, p)| chars.get(i) == Some(&p))
}

fn match_token(chars: &[char], p: usize) -> Option<(Kind, usize)> {
    let n = chars.len();
    let c = *chars.get(p)?;
    if is_decimal(c) {
        let mut i = p;
        while i < n && is_decimal(chars[i]) {
            i += 1;
        }
        if i + 1 < n && chars[i] == '.' && is_decimal(chars[i + 1]) {
            let mut j = i + 1;
            while j < n && is_decimal(chars[j]) {
                j += 1;
            }
            return Some((Kind::Num, j));
        }
        return Some((Kind::Num, i));
    }
    if c == '\'' || c == '"' {
        let mut i = p + 1;
        while i < n {
            let ch = chars[i];
            if ch == c {
                return Some((Kind::Str, i + 1));
            }
            if ch == '\\' {
                if i + 1 < n && chars[i + 1] != '\n' {
                    i += 2;
                    continue;
                }
                return None;
            }
            i += 1;
        }
        return None;
    }
    if c.is_ascii_alphabetic() || c == '_' {
        let mut i = p + 1;
        while i < n && (chars[i].is_ascii_alphanumeric() || chars[i] == '_' || chars[i] == '.') {
            i += 1;
        }
        return Some((Kind::Ident, i));
    }
    for op in MULTI_OPS {
        if starts_with_at(chars, p, op) {
            return Some((Kind::Op, p + op.chars().count()));
        }
    }
    SINGLE_OPS.contains(c).then_some((Kind::Op, p + 1))
}

fn tokenize(expression: &str) -> EResult<Vec<Token>> {
    let chars: Vec<char> = expression.chars().collect();
    let n = chars.len();
    let mut tokens = Vec::new();
    let mut pos = 0;
    while pos < n {
        if chars[pos..].iter().all(|&c| pystr::is_space(c)) {
            break;
        }
        let mut p = pos;
        while p < n && pystr::is_space(chars[p]) {
            p += 1;
        }
        let Some((kind, end)) = match_token(&chars, p) else {
            let rest: String = chars[pos..].iter().collect();
            let snippet: String = pystr::strip(&rest).chars().take(20).collect();
            return expr_err(format!("Unsupported token {}", pystr::repr(&snippet)));
        };
        tokens.push(Token {
            kind,
            text: chars[p..end].iter().collect(),
        });
        pos = end;
    }
    Ok(tokens)
}

#[derive(Debug, Clone)]
enum Node {
    Lit(Value),
    Ident(String),
    Ternary(Box<Node>, Box<Node>, Box<Node>),
    Or(Box<Node>, Box<Node>),
    And(Box<Node>, Box<Node>),
    Not(Box<Node>),
    Neg(Box<Node>),
    Eq {
        negate: bool,
        left: Box<Node>,
        right: Box<Node>,
    },
    Cmp(&'static str, Box<Node>, Box<Node>),
    Arith(char, Box<Node>, Box<Node>),
    Includes(String, Box<Node>),
    Call(&'static str, Vec<Node>),
}

struct Parser<'a> {
    tokens: &'a [Token],
    idx: usize,
    frames: usize,
}

/// `re.sub(r"\\(.)", r"\1", text)`.
fn unescape(text: &str) -> String {
    let chars: Vec<char> = text.chars().collect();
    let mut out = String::with_capacity(text.len());
    let mut i = 0;
    while i < chars.len() {
        if chars[i] == '\\' && i + 1 < chars.len() && chars[i + 1] != '\n' {
            out.push(chars[i + 1]);
            i += 2;
        } else {
            out.push(chars[i]);
            i += 1;
        }
    }
    out
}

fn function_arity(name: &str) -> Option<(&'static str, usize, Option<usize>)> {
    Some(match name {
        "concat" => ("concat", 0, None),
        "upper" => ("upper", 1, Some(1)),
        "lower" => ("lower", 1, Some(1)),
        "coalesce" => ("coalesce", 1, None),
        "now_utc" => ("now_utc", 0, Some(0)),
        _ => return None,
    })
}

impl Parser<'_> {
    fn nest<T>(&mut self, f: impl FnOnce(&mut Self) -> EResult<T>) -> EResult<T> {
        self.frames += 1;
        if self.frames > FRAME_BUDGET {
            return Err(Raise::recursion().into());
        }
        let out = f(self);
        self.frames -= 1;
        out
    }

    fn parse(&mut self) -> EResult<Node> {
        if self.tokens.is_empty() {
            return expr_err("Empty expression");
        }
        let node = self.ternary()?;
        if self.idx != self.tokens.len() {
            return expr_err(format!(
                "Unexpected token {}",
                pystr::repr(&self.tokens[self.idx].text)
            ));
        }
        Ok(node)
    }

    fn take_op(&mut self, ops: &[&'static str]) -> Option<&'static str> {
        let token = self.tokens.get(self.idx)?;
        if token.kind != Kind::Op {
            return None;
        }
        let op = ops.iter().find(|op| **op == token.text)?;
        self.idx += 1;
        Some(op)
    }

    fn expect_op(&mut self, op: &'static str) -> EResult<()> {
        if self.take_op(&[op]).is_none() {
            return expr_err(format!(
                "Malformed expression: expected {}",
                pystr::repr(op)
            ));
        }
        Ok(())
    }

    fn ternary(&mut self) -> EResult<Node> {
        self.nest(|p| {
            let cond = p.or()?;
            if p.take_op(&["?"]).is_some() {
                let when_true = p.ternary()?;
                if p.take_op(&[":"]).is_none() {
                    return expr_err("Malformed ternary expression");
                }
                let when_false = p.ternary()?;
                return Ok(Node::Ternary(
                    Box::new(cond),
                    Box::new(when_true),
                    Box::new(when_false),
                ));
            }
            Ok(cond)
        })
    }

    fn or(&mut self) -> EResult<Node> {
        self.nest(|p| {
            let mut node = p.and()?;
            while p.take_op(&["||"]).is_some() {
                node = Node::Or(Box::new(node), Box::new(p.and()?));
            }
            Ok(node)
        })
    }

    fn and(&mut self) -> EResult<Node> {
        self.nest(|p| {
            let mut node = p.equality()?;
            while p.take_op(&["&&"]).is_some() {
                node = Node::And(Box::new(node), Box::new(p.equality()?));
            }
            Ok(node)
        })
    }

    fn equality(&mut self) -> EResult<Node> {
        self.nest(|p| {
            let mut node = p.relational()?;
            while let Some(op) = p.take_op(&["===", "!==", "==", "!="]) {
                let right = p.relational()?;
                node = Node::Eq {
                    negate: op == "!==" || op == "!=",
                    left: Box::new(node),
                    right: Box::new(right),
                };
            }
            Ok(node)
        })
    }

    fn relational(&mut self) -> EResult<Node> {
        self.nest(|p| {
            let mut node = p.additive()?;
            while let Some(op) = p.take_op(&[">=", "<=", ">", "<"]) {
                node = Node::Cmp(op, Box::new(node), Box::new(p.additive()?));
            }
            Ok(node)
        })
    }

    fn additive(&mut self) -> EResult<Node> {
        self.nest(|p| {
            let mut node = p.multiplicative()?;
            while let Some(op) = p.take_op(&["+", "-"]) {
                let op = op.chars().next().unwrap_or('+');
                node = Node::Arith(op, Box::new(node), Box::new(p.multiplicative()?));
            }
            Ok(node)
        })
    }

    fn multiplicative(&mut self) -> EResult<Node> {
        self.nest(|p| {
            let mut node = p.unary()?;
            while let Some(op) = p.take_op(&["*", "/", "%"]) {
                let op = op.chars().next().unwrap_or('*');
                node = Node::Arith(op, Box::new(node), Box::new(p.unary()?));
            }
            Ok(node)
        })
    }

    fn unary(&mut self) -> EResult<Node> {
        self.nest(|p| {
            if p.take_op(&["!"]).is_some() {
                return Ok(Node::Not(Box::new(p.unary()?)));
            }
            if p.take_op(&["-"]).is_some() {
                return Ok(Node::Neg(Box::new(p.unary()?)));
            }
            p.primary()
        })
    }

    fn call_args(&mut self) -> EResult<Vec<Node>> {
        self.nest(|p| {
            let mut args = Vec::new();
            if p.take_op(&[")"]).is_some() {
                return Ok(args);
            }
            loop {
                args.push(p.ternary()?);
                if p.take_op(&[","]).is_some() {
                    continue;
                }
                p.expect_op(")")?;
                return Ok(args);
            }
        })
    }

    fn primary(&mut self) -> EResult<Node> {
        self.nest(|p| {
            let Some(token) = p.tokens.get(p.idx) else {
                return expr_err("Malformed expression: unexpected end");
            };
            let text = token.text.clone();
            match token.kind {
                Kind::Op => {
                    if text == "(" {
                        p.idx += 1;
                        let node = p.ternary()?;
                        p.expect_op(")")?;
                        return Ok(node);
                    }
                    expr_err(format!("Unsupported token {}", pystr::repr(&text)))
                }
                Kind::Num => {
                    p.idx += 1;
                    Ok(Node::Lit(if text.contains('.') {
                        Value::Float(parse_float(&text)?)
                    } else {
                        num::int_value(&parse_int(&text)?)
                    }))
                }
                Kind::Str => {
                    p.idx += 1;
                    let inner: String = {
                        let chars: Vec<char> = text.chars().collect();
                        chars[1..chars.len() - 1].iter().collect()
                    };
                    Ok(Node::Lit(Value::str(unescape(&inner))))
                }
                Kind::Ident => {
                    p.idx += 1;
                    let lowered = text.to_ascii_lowercase();
                    match lowered.as_str() {
                        "true" => return Ok(Node::Lit(Value::Bool(true))),
                        "false" => return Ok(Node::Lit(Value::Bool(false))),
                        "null" => return Ok(Node::Lit(Value::Null)),
                        _ => {}
                    }
                    if p.take_op(&["("]).is_some() {
                        let mut args = p.call_args()?;
                        if lowered.ends_with(".includes") {
                            if args.len() != 1 {
                                return expr_err("includes() expects exactly one argument");
                            }
                            let field = text[..text.len() - ".includes".len()].to_owned();
                            return Ok(Node::Includes(field, Box::new(args.remove(0))));
                        }
                        let Some((name, low, high)) = function_arity(&lowered) else {
                            return expr_err(format!(
                                "Unsupported function {}",
                                pystr::repr(&text)
                            ));
                        };
                        if args.len() < low || high.is_some_and(|h| args.len() > h) {
                            return expr_err(format!(
                                "{lowered}() received {} argument(s)",
                                args.len()
                            ));
                        }
                        return Ok(Node::Call(name, args));
                    }
                    Ok(Node::Ident(text))
                }
            }
        })
    }
}

fn parse_operator_expression(expression: &str) -> EResult<Node> {
    let tokens = tokenize(expression)?;
    Parser {
        tokens: &tokens,
        idx: 0,
        frames: 0,
    }
    .parse()
}

/// `_truthy` of the expression language: text is false when blank, `false`
/// or `0`.
fn truthy(value: &Value, host: &dyn Host) -> Result<bool, Raise> {
    if value.is_null() {
        return Ok(false);
    }
    if let Some(text) = as_text(value, host) {
        let stripped = pystr::strip(&text);
        return Ok(
            !stripped.is_empty() && !matches!(pyobj::lower(stripped).as_str(), "false" | "0")
        );
    }
    pyobj::truthy(value, host)
}

/// `_to_number`: numbers as they are, numeric text parsed, `bool` excluded.
fn to_number(value: &Value, host: &dyn Host) -> Option<Num> {
    let scalar = as_scalar(value, host);
    match scalar {
        Value::Int(_) | Value::BigInt(_) | Value::Float(_) => Num::from_value(&scalar),
        Value::Str(s) => {
            let text = pystr::strip(&s);
            if text.is_empty() {
                return None;
            }
            match parse_int(text) {
                Ok(i) => Some(Num::Int(i)),
                Err(_) => parse_float(text).ok().map(Num::Float),
            }
        }
        _ => None,
    }
}

fn require_number(value: &Value, node: &Node, host: &dyn Host) -> EResult<Num> {
    if let Some(n) = to_number(value, host) {
        return Ok(n);
    }
    let label = match node {
        Node::Ident(name) => name.clone(),
        _ => py_repr(value, host)?,
    };
    expr_err(format!("Operand {label} is not numeric"))
}

fn loose_equal(left: &Value, right: &Value, host: &dyn Host) -> Result<bool, Raise> {
    if let (Some(l), Some(r)) = (to_number(left, host), to_number(right, host)) {
        return Ok(num::eq(&l, &r));
    }
    Ok(coerce_str(left, host)? == coerce_str(right, host)?)
}

struct Evaluator<'a> {
    event: &'a Map,
    host: &'a dyn Host,
    frames: usize,
}

impl Evaluator<'_> {
    fn eval(&mut self, node: &Node) -> EResult<Value> {
        self.frames += 1;
        if self.frames > FRAME_BUDGET {
            return Err(Raise::recursion().into());
        }
        let out = self.eval_inner(node);
        self.frames -= 1;
        out
    }

    fn eval_inner(&mut self, node: &Node) -> EResult<Value> {
        let host = self.host;
        match node {
            Node::Lit(v) => Ok(v.clone()),
            Node::Ident(name) => Ok(resolve_field(self.event, name)),
            Node::Ternary(cond, when_true, when_false) => {
                let c = self.eval(cond)?;
                if truthy(&c, host)? {
                    self.eval(when_true)
                } else {
                    self.eval(when_false)
                }
            }
            Node::Or(left, right) => {
                let l = self.eval(left)?;
                if truthy(&l, host)? {
                    Ok(l)
                } else {
                    self.eval(right)
                }
            }
            Node::And(left, right) => {
                let l = self.eval(left)?;
                if truthy(&l, host)? {
                    self.eval(right)
                } else {
                    Ok(l)
                }
            }
            Node::Not(inner) => {
                let v = self.eval(inner)?;
                Ok(Value::Bool(!truthy(&v, host)?))
            }
            Node::Neg(inner) => {
                let v = self.eval(inner)?;
                Ok(num::neg(&require_number(&v, inner, host)?).into_value())
            }
            Node::Eq {
                negate,
                left,
                right,
            } => {
                let l = self.eval(left)?;
                let mut r = self.eval(right)?;
                if r.is_null() {
                    if let Node::Ident(name) = right.as_ref() {
                        r = Value::str(name);
                    }
                }
                let equal = loose_equal(&l, &r, host)?;
                Ok(Value::Bool(equal != *negate))
            }
            Node::Cmp(op, left, right) => {
                let l = self.eval(left)?;
                let r = self.eval(right)?;
                let ordering = match (to_number(&l, host), to_number(&r, host)) {
                    (Some(a), Some(b)) => num::cmp(&a, &b),
                    _ => match (as_text(&l, host), as_text(&r, host)) {
                        (Some(a), Some(b)) => Some(a.cmp(&b)),
                        _ => return Ok(Value::Bool(false)),
                    },
                };
                let result = match ordering {
                    None => false,
                    Some(o) => match *op {
                        ">=" => o != Ordering::Less,
                        "<=" => o != Ordering::Greater,
                        ">" => o == Ordering::Greater,
                        _ => o == Ordering::Less,
                    },
                };
                Ok(Value::Bool(result))
            }
            Node::Arith(op, left, right) => {
                let l = self.eval(left)?;
                let r = self.eval(right)?;
                if *op == '+'
                    && (to_number(&l, host).is_none() || to_number(&r, host).is_none())
                    && (as_text(&l, host).is_some() || as_text(&r, host).is_some())
                {
                    return Ok(Value::str(coerce_str(&l, host)? + &coerce_str(&r, host)?));
                }
                let a = require_number(&l, left, host)?;
                let b = require_number(&r, right, host)?;
                let result = match op {
                    '+' => num::add(&a, &b)?,
                    '-' => num::sub(&a, &b)?,
                    '*' => num::mul(&a, &b)?,
                    _ => {
                        if b.is_zero() {
                            return expr_err("Division by zero");
                        }
                        if *op == '%' {
                            num::modulo(&a, &b)?
                        } else {
                            let quotient = num::true_div(&a, &b)?;
                            match (&a, &b) {
                                (Num::Int(x), Num::Int(y)) if num::modulo(&a, &b)?.is_zero() => {
                                    Num::Int(num::floor_div_int(x, y))
                                }
                                _ => quotient,
                            }
                        }
                    }
                };
                Ok(result.into_value())
            }
            Node::Includes(field, needle) => {
                let haystack = resolve_field(self.event, field);
                let needle = self.eval(needle)?;
                if let Value::Array(items) = &haystack {
                    for item in items.iter() {
                        if py_eq(&needle, item, host)? {
                            return Ok(Value::Bool(true));
                        }
                    }
                    return Ok(Value::Bool(false));
                }
                if let Value::Opaque(o) = &haystack {
                    if let Some(found) = host.opaque_contains(o, &needle)? {
                        return Ok(Value::Bool(found));
                    }
                }
                Ok(Value::Bool(
                    coerce_str(&haystack, host)?.contains(&coerce_str(&needle, host)?),
                ))
            }
            Node::Call(name, arg_nodes) => {
                let mut args = Vec::with_capacity(arg_nodes.len());
                for arg in arg_nodes {
                    args.push(self.eval(arg)?);
                }
                call_function(name, &args, host)
            }
        }
    }
}

fn call_function(name: &str, args: &[Value], host: &dyn Host) -> EResult<Value> {
    match name {
        "concat" => {
            let mut out = String::new();
            for a in args {
                out.push_str(&coerce_str(a, host)?);
            }
            Ok(Value::str(out))
        }
        "upper" => Ok(Value::str(pyobj::upper(&coerce_str(&args[0], host)?))),
        "lower" => Ok(Value::str(pyobj::lower(&coerce_str(&args[0], host)?))),
        "coalesce" => {
            for a in args {
                if !a.is_null() && !coerce_str(a, host)?.is_empty() {
                    return Ok(a.clone());
                }
            }
            Ok(args.last().cloned().unwrap_or_else(|| Value::str("")))
        }
        _ => Ok(Value::str(datetime::now_utc_iso())),
    }
}

/// Evaluate an operator expression (comparisons, arithmetic, ternary, ...).
pub fn evaluate_operator_expression(
    expression: &str,
    event: &Map,
    host: &dyn Host,
) -> EResult<Value> {
    let node = parse_operator_expression(expression)?;
    Evaluator {
        event,
        host,
        frames: 0,
    }
    .eval(&node)
}

fn split_args(blob: &[char]) -> Vec<String> {
    let mut args = Vec::new();
    let (mut depth, mut in_single, mut in_double, mut start) = (0i64, false, false, 0usize);
    for (i, &ch) in blob.iter().enumerate() {
        if ch == '\'' && !in_double {
            in_single = !in_single;
        } else if ch == '"' && !in_single {
            in_double = !in_double;
        } else if !in_single && !in_double {
            if ch == '(' {
                depth += 1;
            } else if ch == ')' {
                depth -= 1;
            } else if ch == ',' && depth == 0 {
                let arg: String = blob[start..i].iter().collect();
                args.push(pystr::strip(&arg).to_owned());
                start = i + 1;
            }
        }
    }
    let tail: String = blob[start.min(blob.len())..].iter().collect();
    let tail = pystr::strip(&tail);
    if !tail.is_empty() {
        args.push(tail.to_owned());
    }
    args
}

fn is_ident_text(t: &str) -> bool {
    let b = t.as_bytes();
    !b.is_empty()
        && (b[0].is_ascii_alphabetic() || b[0] == b'_')
        && b[1..]
            .iter()
            .all(|&c| c.is_ascii_alphanumeric() || c == b'_' || c == b'.')
}

/// `-?\d+` (`with_fraction`: `-?\d+\.\d+`) as a full match.
fn is_number_literal(t: &str, with_fraction: bool) -> bool {
    let chars: Vec<char> = t.chars().collect();
    let mut i = usize::from(chars.first() == Some(&'-'));
    let digits = |i: &mut usize| {
        let start = *i;
        while *i < chars.len() && is_decimal(chars[*i]) {
            *i += 1;
        }
        *i > start
    };
    if !digits(&mut i) {
        return false;
    }
    if with_fraction {
        if chars.get(i) != Some(&'.') {
            return false;
        }
        i += 1;
        if !digits(&mut i) {
            return false;
        }
    }
    i == chars.len()
}

fn parse_literal(token: &str, event: &Map) -> EResult<Value> {
    let t = pystr::strip(token);
    if t.is_empty() {
        return Ok(Value::str(""));
    }
    if (t.starts_with('\'') && t.ends_with('\'')) || (t.starts_with('"') && t.ends_with('"')) {
        let chars: Vec<char> = t.chars().collect();
        let inner: String = if chars.len() >= 2 {
            chars[1..chars.len() - 1].iter().collect()
        } else {
            String::new()
        };
        return Ok(Value::str(inner));
    }
    match pyobj::lower(t).as_str() {
        "true" => return Ok(Value::Bool(true)),
        "false" => return Ok(Value::Bool(false)),
        _ => {}
    }
    if is_number_literal(t, false) {
        return Ok(num::int_value(&parse_int(t)?));
    }
    if is_number_literal(t, true) {
        return Ok(Value::Float(parse_float(t)?));
    }
    if is_ident_text(t) {
        return Ok(resolve_field(event, t));
    }
    expr_err(format!("Unsupported token {}", pystr::repr(t)))
}

fn evaluate_function(name: &str, blob: &[char], event: &Map, host: &dyn Host) -> EResult<Value> {
    let mut args = Vec::new();
    for raw in split_args(blob) {
        args.push(parse_literal(&raw, event)?);
    }
    match name {
        "upper" | "lower" if args.len() != 1 => {
            expr_err(format!("{name}() expects exactly one argument"))
        }
        _ => call_function(name, &args, host),
    }
}

fn slice(chars: &[char], start: usize, end: usize) -> &[char] {
    let end = end.min(chars.len());
    let start = start.min(end);
    &chars[start..end]
}

fn find(haystack: &[char], needle: &[char], from: usize) -> Option<usize> {
    if needle.is_empty() || from > haystack.len() {
        return None;
    }
    (from..=haystack.len().saturating_sub(needle.len()))
        .find(|&i| haystack[i..].starts_with(needle))
}

fn replace_innermost_function(
    expr: &[char],
    event: &Map,
    host: &dyn Host,
) -> EResult<Option<Vec<char>>> {
    let text: String = expr.iter().collect();
    let lower: Vec<char> = pyobj::lower(&text).chars().collect();
    for name in FUNCTION_NAMES {
        let pattern: Vec<char> = format!("{name}(").chars().collect();
        let mut search_from = 0;
        while let Some(idx) = find(&lower, &pattern, search_from) {
            let open_paren = idx + name.len();
            let mut depth = 1i64;
            let mut pos = open_paren + 1;
            let (mut in_single, mut in_double) = (false, false);
            while pos < expr.len() && depth > 0 {
                let ch = expr[pos];
                if ch == '\'' && !in_double {
                    in_single = !in_single;
                } else if ch == '"' && !in_single {
                    in_double = !in_double;
                } else if !in_single && !in_double {
                    if ch == '(' {
                        depth += 1;
                    } else if ch == ')' {
                        depth -= 1;
                    }
                }
                pos += 1;
            }
            if depth != 0 {
                break;
            }
            let blob = slice(expr, open_paren + 1, pos.saturating_sub(1));
            if blob.contains(&'(') {
                search_from = open_paren + 1;
                continue;
            }
            let result = evaluate_function(name, blob, event, host)?;
            let mut out: Vec<char> = slice(expr, 0, idx).to_vec();
            out.extend(py_repr(&result, host)?.chars());
            out.extend_from_slice(slice(expr, pos, expr.len()));
            return Ok(Some(out));
        }
    }
    Ok(None)
}

fn evaluate_function_expression(expression: &str, event: &Map, host: &dyn Host) -> EResult<Value> {
    let mut expr: Vec<char> = pystr::strip(expression).chars().collect();
    if expr.is_empty() {
        return expr_err("Empty expression");
    }
    let mut settled = false;
    for _ in 0..64 {
        match replace_innermost_function(&expr, event, host)? {
            Some(next) => expr = next,
            None => {
                settled = true;
                break;
            }
        }
    }
    if !settled {
        return expr_err("Expression too complex");
    }
    let text: String = expr.into_iter().collect();
    parse_literal(&text, event)
}

/// `re.sub(r"\{\{\s*([^}]+?)\s*\}\}", repl, text)`; `repl` receives the
/// text between the braces (unstripped).
fn substitute_refs(
    text: &str,
    mut repl: impl FnMut(&str) -> Result<String, Raise>,
) -> Result<String, Raise> {
    let chars: Vec<char> = text.chars().collect();
    let n = chars.len();
    let mut out = String::with_capacity(text.len());
    let mut i = 0;
    while i < n {
        if i + 1 < n && chars[i] == '{' && chars[i + 1] == '{' {
            let mut j = i + 2;
            while j < n && chars[j] != '}' {
                j += 1;
            }
            if j > i + 2 && j + 1 < n && chars[j + 1] == '}' {
                let content: String = chars[i + 2..j].iter().collect();
                out.push_str(&repl(&content)?);
                i = j + 2;
                continue;
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    Ok(out)
}

fn substitute_field_refs(expression: &str, event: &Map, host: &dyn Host) -> Result<String, Raise> {
    substitute_refs(expression, |content| {
        let value = resolve_field(event, pystr::strip(content));
        match &value {
            Value::Str(s) => Ok(pystr::repr(s)),
            Value::Null => Ok("''".to_owned()),
            Value::Opaque(o) if as_text(&value, host).is_some() => host.opaque_repr(o),
            other => Ok(pystr::repr(&py_str(other, host)?)),
        }
    })
}

/// Evaluate a calculated enrichment expression against `event`.
pub fn evaluate_calculated_expression(
    expression: &str,
    event: &Map,
    host: &dyn Host,
) -> Result<Value, Fail> {
    let raw = pystr::strip(expression);
    if raw.is_empty() {
        return expr_err("Empty expression");
    }
    let has_refs = raw.contains("{{");
    let lowered = pyobj::lower(raw);
    let has_function = FUNCTION_NAMES
        .iter()
        .any(|name| lowered.contains(&format!("{name}(")));
    if has_refs || has_function {
        let candidate = if has_refs {
            substitute_field_refs(raw, event, host)?
        } else {
            raw.to_owned()
        };
        return match evaluate_function_expression(&candidate, event, host) {
            Err(Fail::Expr(_)) => evaluate_operator_expression(&candidate, event, host),
            other => other,
        };
    }
    if is_ident_text(raw) {
        return Ok(resolve_field(event, raw));
    }
    evaluate_operator_expression(raw, event, host)
}

/// Evaluate a Conditional-rule `when` clause.
pub fn evaluate_condition_expression(
    condition: &str,
    event: &Map,
    host: &dyn Host,
) -> Result<bool, Fail> {
    let value = evaluate_operator_expression(condition, event, host)?;
    Ok(truthy(&value, host)?)
}

/// Why `expression` cannot be evaluated, or `None` when it is supported.
pub fn expression_syntax_error(expression: &str) -> Result<Option<String>, Raise> {
    let text = pystr::strip(expression);
    if text.is_empty() {
        return Ok(Some("Expression is empty".to_owned()));
    }
    let placeholder = substitute_refs(text, |_| Ok("__field__".to_owned()))?;
    match parse_operator_expression(&placeholder) {
        Ok(_) => Ok(None),
        Err(Fail::Expr(message)) => Ok(Some(message)),
        Err(Fail::Raise(err)) => Err(err),
    }
}

/// `_FIELD_REF_RE.findall(expression)`: the `{{ field }}` references.
#[must_use]
pub fn field_references(expression: &str) -> Vec<String> {
    let mut refs = Vec::new();
    let _ = substitute_refs(expression, |content| {
        // Group 1 of the pattern: the content without surrounding whitespace,
        // or its last character when it is all whitespace.
        let stripped = pystr::strip(content);
        refs.push(if stripped.is_empty() {
            content.chars().last().map(String::from).unwrap_or_default()
        } else {
            stripped.to_owned()
        });
        Ok(String::new())
    });
    refs
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::enrich::{PlainHost, RaiseKind};
    use drc_core::json;

    fn event() -> Map {
        json::parse(
            r#"{"a": 7, "b": 2, "s": "abc", "n": "12", "f": 2.5, "flag": "false", "tags": ["x", "y", 3],
                "nested": {"v": "deep"}, "zero": 0, "big": 9007199254740993, "neg": -3, "name": "Kim", "nil": null}"#,
        )
        .unwrap()
        .as_object()
        .unwrap()
        .clone()
    }

    fn eval(expr: &str) -> Result<String, String> {
        let host = PlainHost;
        match evaluate_calculated_expression(expr, &event(), &host) {
            Ok(v) => Ok(py_repr(&v, &host).unwrap()),
            Err(Fail::Expr(m)) => Err(m),
            Err(Fail::Raise(r)) => Err(format!("{:?}: {}", r.kind, r.message)),
        }
    }

    #[test]
    fn arithmetic_and_comparisons() {
        assert_eq!(eval("a + b").unwrap(), "9");
        assert_eq!(eval("a / b").unwrap(), "3.5");
        assert_eq!(eval("a * 2 / 7").unwrap(), "2");
        assert_eq!(eval("a % b").unwrap(), "1");
        assert_eq!(eval("neg % b").unwrap(), "1");
        assert_eq!(eval("-a").unwrap(), "-7");
        assert_eq!(eval("n + 1").unwrap(), "13");
        assert_eq!(eval("s + 1").unwrap(), "'abc1'");
        assert_eq!(eval("big + 0.0").unwrap(), "9007199254740992.0");
        assert_eq!(eval("big > 9007199254740992.0").unwrap(), "True");
        assert_eq!(
            eval("big * big").unwrap(),
            "81129638414606699710187514626049"
        );
        assert_eq!(eval("a / zero").unwrap_err(), "Division by zero");
        assert_eq!(eval("s * 2").unwrap_err(), "Operand s is not numeric");
        assert_eq!(eval("'x' - 1").unwrap_err(), "Operand 'x' is not numeric");
        assert_eq!(eval("a > b ? 'yes' : 'no'").unwrap(), "'yes'");
        assert_eq!(eval("s == abc").unwrap(), "True");
        assert_eq!(eval("n === 12.0").unwrap(), "True");
        assert_eq!(eval("s > 'abb'").unwrap(), "True");
        assert_eq!(eval("s > 1").unwrap(), "False");
        assert_eq!(eval("flag || 'fallback'").unwrap(), "'fallback'");
        assert_eq!(eval("!flag").unwrap(), "True");
        assert_eq!(eval("tags.includes('y')").unwrap(), "True");
        assert_eq!(eval("tags.includes(3.0)").unwrap(), "True");
        assert_eq!(eval("s.includes('bc')").unwrap(), "True");
        assert_eq!(eval("nested.v").unwrap(), "'deep'");
        assert_eq!(eval("10 / 4").unwrap(), "2.5");
        assert_eq!(eval("\u{0661}\u{0662} + 1").unwrap(), "13");
        assert_eq!(eval("'it\\'s' + 'x'").unwrap(), "\"it'sx\"");
    }

    #[test]
    fn functions_and_references() {
        assert_eq!(eval("concat(name, '-', a)").unwrap(), "'Kim-7'");
        assert_eq!(eval("upper(concat(name, 'x'))").unwrap(), "'KIMX'");
        assert_eq!(eval("lower({{ name }})").unwrap(), "'kim'");
        assert_eq!(eval("coalesce(nil, '', s)").unwrap(), "'abc'");
        assert_eq!(eval("upper(a) == '7' ? 1 : 2").unwrap(), "1");
        assert_eq!(eval("{{ a }}").unwrap(), "'7'");
        assert_eq!(
            eval("upper(a, b)").unwrap_err(),
            "upper() received 2 argument(s)"
        );
        assert_eq!(eval("concat([1])").unwrap_err(), "Unsupported token '[1])'");
        assert_eq!(eval("foo(1)").unwrap_err(), "Unsupported function 'foo'");
        assert_eq!(eval("").unwrap_err(), "Empty expression");
        assert_eq!(
            eval("a +").unwrap_err(),
            "Malformed expression: unexpected end"
        );
        assert_eq!(
            eval("(a").unwrap_err(),
            "Malformed expression: expected ')'"
        );
        assert_eq!(eval("a ? b").unwrap_err(), "Malformed ternary expression");
        assert_eq!(eval("a b").unwrap_err(), "Unexpected token 'b'");
        assert_eq!(eval("a # b").unwrap_err(), "Unsupported token '# b'");
        assert!(eval("now_utc()").unwrap().ends_with("Z'"));
    }

    #[test]
    fn python_exceptions_escape() {
        let digits = "1".repeat(5000);
        assert!(
            eval(&format!("a + {digits}"))
                .unwrap_err()
                .starts_with("Value: Exceeds the limit (4300 digits)")
        );
        let deep = format!("{}a{}", "(".repeat(200), ")".repeat(200));
        assert_eq!(
            eval(&deep).unwrap_err(),
            "Recursion: maximum recursion depth exceeded"
        );
        let shallow = format!("{}a{}", "(".repeat(50), ")".repeat(50));
        assert_eq!(eval(&shallow).unwrap(), "7");
        let big = format!("{} / 1", "9".repeat(400));
        assert_eq!(
            eval(&big).unwrap_err(),
            "Overflow: integer division result too large for a float"
        );
    }

    #[test]
    fn syntax_errors() {
        assert_eq!(
            expression_syntax_error("  ").unwrap().as_deref(),
            Some("Expression is empty")
        );
        assert_eq!(expression_syntax_error("{{ a }} + 1").unwrap(), None);
        assert_eq!(
            expression_syntax_error("a ==").unwrap().as_deref(),
            Some("Malformed expression: unexpected end")
        );
        assert_eq!(
            field_references("{{a}} + {{ b.c }} {{   }}"),
            ["a", "b.c", " "]
        );
        let err = expression_syntax_error(&"!".repeat(2000)).unwrap_err();
        assert_eq!(err.kind, RaiseKind::Recursion);
    }

    #[test]
    fn conditions() {
        let host = PlainHost;
        let ev = event();
        assert!(evaluate_condition_expression("a > 5 && s == 'abc'", &ev, &host).unwrap());
        assert!(!evaluate_condition_expression("zero", &ev, &host).unwrap());
        assert!(!evaluate_condition_expression("flag", &ev, &host).unwrap());
    }
}
