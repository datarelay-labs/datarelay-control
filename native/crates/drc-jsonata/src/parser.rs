//! Pratt parser and AST post-processing (port of `jsonata.parser`).
//!
//! The reference implementation mutates a graph of `Symbol` objects while it
//! post-processes the parse tree (ancestor slots are shared between nodes and
//! relabelled late). The port keeps that graph in an arena so every mutation
//! happens exactly as in Python, then freezes the result into [`Node`]s.

use std::sync::Arc;

use crate::ast::{BinOp, Group, Kind, Node, SortTerm, Stage};
use crate::error::{JErr, JResult};
use crate::lexer::{Lexer, TokVal, operator_bp};
use crate::regex::JRegex;
use crate::signature::Signature;
use crate::value::Num;

type Id = usize;
type ListId = usize;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Class {
    Terminal,
    Plain,
    Infix,
    InfixAndPrefix,
    Prefix,
    FieldWildcard,
    ParentOp,
    AndOrIn,
    DescWildcard,
    FuncInvocation,
    ArrayCons,
    OrderBy,
    ObjectCons,
    BindVar,
    FocusBind,
    IndexBind,
    Ternary,
    Coalesce,
    Default,
    ObjTransformer,
}

#[derive(Clone, Debug)]
enum SVal {
    None,
    Str(String),
    Num(Num),
    Bool(bool),
    Regex(Arc<JRegex>),
}

impl SVal {
    fn py_str(&self) -> Option<String> {
        match self {
            SVal::None => None,
            SVal::Str(s) => Some(s.clone()),
            SVal::Num(n) => Some(n.to_jv().py_str()),
            SVal::Bool(b) => Some(if *b { "True".into() } else { "False".into() }),
            SVal::Regex(r) => {
                Some(crate::value::JV::func(crate::value::Func::Regex(r.clone())).py_repr())
            }
        }
    }

    fn is(&self, s: &str) -> bool {
        matches!(self, SVal::Str(x) if x == s)
    }
}

#[derive(Clone, Debug)]
struct Sym {
    id: Option<String>,
    class: Class,
    typ: Option<String>,
    value: SVal,
    bp: i64,
    lbp: i64,
    position: i64,
    keep_array: bool,
    descending: bool,
    expression: Option<Id>,
    seeking_parent: Option<ListId>,
    steps: Option<Vec<Id>>,
    slot: Option<Id>,
    keep_singleton_array: bool,
    consarray: bool,
    level: i64,
    focus: Option<String>,
    thunk: bool,
    procedure: Option<Id>,
    arguments: Option<Vec<Id>>,
    body: Option<Id>,
    predicate: Option<Vec<Id>>,
    stages: Option<Vec<Id>>,
    tuple: bool,
    expr: Option<Id>,
    group: Option<Id>,
    lhs: Option<Id>,
    rhs: Option<Id>,
    lhs_object: Option<Vec<(Id, Id)>>,
    rhs_object: Option<Vec<(Id, Id)>>,
    rhs_terms: Option<Vec<Id>>,
    terms: Option<Vec<Id>>,
    condition: Option<Id>,
    then: Option<Id>,
    else_: Option<Id>,
    expressions: Option<Vec<Id>>,
    signature: Option<Arc<Signature>>,
    pattern: Option<Id>,
    update: Option<Id>,
    delete: Option<Id>,
    label: Option<String>,
    slot_index: i64,
    index_name: Option<String>,
    ancestor: Option<Id>,
}

impl Sym {
    fn new(class: Class, id: Option<&str>, bp: i64) -> Self {
        Sym {
            id: id.map(str::to_string),
            class,
            typ: None,
            value: id.map_or(SVal::None, |s| SVal::Str(s.to_string())),
            bp,
            lbp: 0,
            position: 0,
            keep_array: false,
            descending: false,
            expression: None,
            seeking_parent: None,
            steps: None,
            slot: None,
            keep_singleton_array: false,
            consarray: false,
            level: 0,
            focus: None,
            thunk: false,
            procedure: None,
            arguments: None,
            body: None,
            predicate: None,
            stages: None,
            tuple: false,
            expr: None,
            group: None,
            lhs: None,
            rhs: None,
            lhs_object: None,
            rhs_object: None,
            rhs_terms: None,
            terms: None,
            condition: None,
            then: None,
            else_: None,
            expressions: None,
            signature: None,
            pattern: None,
            update: None,
            delete: None,
            label: None,
            slot_index: 0,
            index_name: None,
            ancestor: None,
        }
    }

    fn typ_is(&self, t: &str) -> bool {
        self.typ.as_deref() == Some(t)
    }
}

/// Symbol table entry: (class, bp, lbp).
fn symbol_proto(id: &str) -> Option<(Class, i64, i64)> {
    let bp = |op: &str| operator_bp(op).unwrap_or(0);
    Some(match id {
        "(end)" | "(name)" | "(literal)" | "(regex)" => (Class::Terminal, 0, 0),
        ":" | ";" | "," | ")" | "]" | "}" | ".." => (Class::Plain, 0, 0),
        "." | "+" | "/" | "=" | "<" | ">" | "!=" | "<=" | ">=" | "&" | "~>" => {
            (Class::Infix, bp(id), bp(id))
        }
        "-" => (Class::InfixAndPrefix, bp(id), bp(id)),
        "*" => (Class::FieldWildcard, bp(id), bp(id)),
        "%" => (Class::ParentOp, bp(id), bp(id)),
        "and" | "or" | "in" => (Class::AndOrIn, bp(id), bp(id)),
        "**" => (Class::DescWildcard, 0, 0),
        "(" => (Class::FuncInvocation, bp("("), bp("(")),
        "[" => (Class::ArrayCons, bp("["), bp("[")),
        "^" => (Class::OrderBy, bp("^"), bp("^")),
        "{" => (Class::ObjectCons, bp("{"), bp("{")),
        ":=" => (Class::BindVar, bp(":="), bp(":=")),
        "@" => (Class::FocusBind, bp("@"), bp("@")),
        "#" => (Class::IndexBind, bp("#"), bp("#")),
        "?" => (Class::Ternary, bp("?"), bp("?")),
        "??" => (Class::Coalesce, bp("??"), bp("??")),
        "?:" => (Class::Default, bp("?:"), bp("?:")),
        "|" => (Class::ObjTransformer, 0, 0),
        _ => return None,
    })
}

pub(crate) struct Parser {
    syms: Vec<Sym>,
    lists: Vec<Vec<Id>>,
    lexer: Lexer,
    node: Id,
    source_len: usize,
    ancestor_label: i64,
    ancestor_index: i64,
    ancestry: Vec<Id>,
    depth: usize,
}

/// Nesting limit of the recursive descent (the reference implementation fails
/// with `RecursionError` on deeply nested expressions).
const MAX_PARSE_DEPTH: usize = 500;

fn recursion_error() -> JErr {
    JErr::py("RecursionError", "maximum recursion depth exceeded")
}

impl Parser {
    fn new(source: &str) -> Self {
        let lexer = Lexer::new(source);
        let source_len = lexer.len();
        Parser {
            syms: Vec::new(),
            lists: Vec::new(),
            lexer,
            node: 0,
            source_len,
            ancestor_label: 0,
            ancestor_index: 0,
            ancestry: Vec::new(),
            depth: 0,
        }
    }

    fn add(&mut self, s: Sym) -> Id {
        self.syms.push(s);
        self.syms.len() - 1
    }

    fn plain(&mut self) -> Id {
        self.add(Sym::new(Class::Plain, None, 0))
    }

    fn table_symbol(&mut self, id: &str) -> JResult<Id> {
        let (class, bp, lbp) =
            symbol_proto(id).ok_or_else(|| JErr::py("KeyError", drc_core::pystr::repr(id)))?;
        let mut s = Sym::new(class, Some(id), bp);
        s.lbp = lbp;
        Ok(self.add(s))
    }

    fn s(&self, id: Id) -> &Sym {
        &self.syms[id]
    }

    fn m(&mut self, id: Id) -> &mut Sym {
        &mut self.syms[id]
    }

    fn cur_id(&self) -> Option<&str> {
        self.syms[self.node].id.as_deref()
    }

    fn cur_is(&self, id: &str) -> bool {
        self.cur_id() == Some(id)
    }

    fn advance(&mut self, id: Option<&str>, infix: bool) -> JResult<Id> {
        if let Some(expected) = id {
            if !self.cur_is(expected) {
                let code = if self.cur_is("(end)") {
                    "S0203"
                } else {
                    "S0202"
                };
                let node = self.s(self.node);
                return Err(JErr::new(
                    code,
                    node.position,
                    Some(expected.to_string()),
                    node.value.py_str(),
                    None,
                ));
            }
        }
        let Some(tok) = self.lexer.next(infix)? else {
            let end = self.table_symbol("(end)")?;
            self.m(end).position = self.source_len as i64;
            self.node = end;
            return Ok(end);
        };
        let (table, typ, value) = match tok.value {
            TokVal::Name(n) => ("(name)".to_string(), "name", SVal::Str(n)),
            TokVal::Variable(n) => ("(name)".to_string(), "variable", SVal::Str(n)),
            TokVal::Operator(op) => (op.clone(), "operator", SVal::Str(op)),
            TokVal::Str(s) => ("(literal)".to_string(), "string", SVal::Str(s)),
            TokVal::Num(n) => ("(literal)".to_string(), "number", SVal::Num(n)),
            TokVal::Bool(b) => ("(literal)".to_string(), "value", SVal::Bool(b)),
            TokVal::Null => ("(literal)".to_string(), "value", SVal::None),
            TokVal::Regex(r) => ("(regex)".to_string(), "regex", SVal::Regex(r)),
        };
        let node = self.table_symbol(&table)?;
        let n = self.m(node);
        n.value = value;
        n.typ = Some(typ.to_string());
        n.position = tok.position;
        self.node = node;
        Ok(node)
    }

    fn expression(&mut self, rbp: i64) -> JResult<Id> {
        self.depth += 1;
        if self.depth > MAX_PARSE_DEPTH {
            return Err(recursion_error());
        }
        let t = self.node;
        self.advance(None, true)?;
        let mut left = self.nud(t)?;
        while rbp < self.s(self.node).lbp {
            let t = self.node;
            self.advance(None, false)?;
            left = self.led(t, left)?;
        }
        self.depth -= 1;
        Ok(left)
    }

    fn nud(&mut self, t: Id) -> JResult<Id> {
        match self.s(t).class {
            Class::Terminal | Class::AndOrIn => Ok(t),
            Class::FieldWildcard => {
                self.m(t).typ = Some("wildcard".into());
                Ok(t)
            }
            Class::ParentOp => {
                self.m(t).typ = Some("parent".into());
                Ok(t)
            }
            Class::DescWildcard => {
                self.m(t).typ = Some("descendant".into());
                Ok(t)
            }
            Class::InfixAndPrefix => {
                // A fresh `Prefix` object (position 0) handles the prefix form.
                let p = self.add(Sym::new(Class::Prefix, self.s(t).id.clone().as_deref(), 0));
                self.prefix_nud(p)
            }
            Class::Prefix => self.prefix_nud(t),
            Class::FuncInvocation => {
                let mut expressions = Vec::new();
                while !self.cur_is(")") {
                    expressions.push(self.expression(0)?);
                    if !self.cur_is(";") {
                        break;
                    }
                    self.advance(Some(";"), false)?;
                }
                self.advance(Some(")"), true)?;
                let n = self.m(t);
                n.typ = Some("block".into());
                n.expressions = Some(expressions);
                Ok(t)
            }
            Class::ArrayCons => {
                let mut a = Vec::new();
                if !self.cur_is("]") {
                    loop {
                        let mut item = self.expression(0)?;
                        if self.cur_is("..") {
                            let range = self.plain();
                            let pos = self.s(self.node).position;
                            {
                                let r = self.m(range);
                                r.typ = Some("binary".into());
                                r.value = SVal::Str("..".into());
                                r.position = pos;
                                r.lhs = Some(item);
                            }
                            self.advance(Some(".."), false)?;
                            let rhs = self.expression(0)?;
                            self.m(range).rhs = Some(rhs);
                            item = range;
                        }
                        a.push(item);
                        if !self.cur_is(",") {
                            break;
                        }
                        self.advance(Some(","), false)?;
                    }
                }
                self.advance(Some("]"), true)?;
                let n = self.m(t);
                n.expressions = Some(a);
                n.typ = Some("unary".into());
                Ok(t)
            }
            Class::ObjectCons => self.object_parser(None),
            Class::ObjTransformer => {
                self.m(t).typ = Some("transform".into());
                let pattern = self.expression(0)?;
                self.m(t).pattern = Some(pattern);
                self.advance(Some("|"), false)?;
                let update = self.expression(0)?;
                self.m(t).update = Some(update);
                if self.cur_is(",") {
                    self.advance(Some(","), false)?;
                    let delete = self.expression(0)?;
                    self.m(t).delete = Some(delete);
                }
                self.advance(Some("|"), false)?;
                Ok(t)
            }
            _ => {
                let s = self.s(t);
                Err(JErr::new("S0211", s.position, s.value.py_str(), None, None))
            }
        }
    }

    fn prefix_nud(&mut self, t: Id) -> JResult<Id> {
        let e = self.expression(70)?;
        let n = self.m(t);
        n.expression = Some(e);
        n.typ = Some("unary".into());
        Ok(t)
    }

    fn led(&mut self, t: Id, left: Id) -> JResult<Id> {
        match self.s(t).class {
            Class::Infix
            | Class::InfixAndPrefix
            | Class::FieldWildcard
            | Class::ParentOp
            | Class::AndOrIn => {
                let bp = self.s(t).bp;
                self.m(t).lhs = Some(left);
                let rhs = self.expression(bp)?;
                let n = self.m(t);
                n.rhs = Some(rhs);
                n.typ = Some("binary".into());
                Ok(t)
            }
            Class::FuncInvocation => self.led_call(t, left),
            Class::ArrayCons => {
                if self.cur_is("]") {
                    let mut step = Some(left);
                    while let Some(s) = step {
                        let sym = self.s(s);
                        if sym.typ_is("binary") && sym.value.is("[") {
                            step = sym.lhs;
                        } else {
                            break;
                        }
                    }
                    if let Some(s) = step {
                        self.m(s).keep_array = true;
                    }
                    self.advance(Some("]"), false)?;
                    Ok(left)
                } else {
                    self.m(t).lhs = Some(left);
                    let rhs = self.expression(0)?;
                    let n = self.m(t);
                    n.rhs = Some(rhs);
                    n.typ = Some("binary".into());
                    self.advance(Some("]"), true)?;
                    Ok(t)
                }
            }
            Class::OrderBy => {
                self.advance(Some("("), false)?;
                let mut terms = Vec::new();
                loop {
                    let term = self.plain();
                    if self.cur_is("<") {
                        self.advance(Some("<"), false)?;
                    } else if self.cur_is(">") {
                        self.m(term).descending = true;
                        self.advance(Some(">"), false)?;
                    }
                    let e = self.expression(0)?;
                    self.m(term).expression = Some(e);
                    terms.push(term);
                    if !self.cur_is(",") {
                        break;
                    }
                    self.advance(Some(","), false)?;
                }
                self.advance(Some(")"), false)?;
                let n = self.m(t);
                n.lhs = Some(left);
                n.rhs_terms = Some(terms);
                n.typ = Some("binary".into());
                Ok(t)
            }
            Class::ObjectCons => self.object_parser(Some(left)),
            Class::BindVar => {
                if !self.s(left).typ_is("variable") {
                    let l = self.s(left);
                    return Err(JErr::new("S0212", l.position, l.value.py_str(), None, None));
                }
                self.m(t).lhs = Some(left);
                let rhs = self.expression(operator_bp(":=").unwrap_or(10) - 1)?;
                let n = self.m(t);
                n.rhs = Some(rhs);
                n.typ = Some("binary".into());
                Ok(t)
            }
            Class::FocusBind | Class::IndexBind => {
                let op = if self.s(t).class == Class::FocusBind {
                    "@"
                } else {
                    "#"
                };
                self.m(t).lhs = Some(left);
                let rhs = self.expression(operator_bp(op).unwrap_or(80))?;
                self.m(t).rhs = Some(rhs);
                if !self.s(rhs).typ_is("variable") {
                    return Err(JErr::new(
                        "S0214",
                        self.s(rhs).position,
                        Some(op.to_string()),
                        None,
                        None,
                    ));
                }
                self.m(t).typ = Some("binary".into());
                Ok(t)
            }
            Class::Ternary => {
                self.m(t).typ = Some("condition".into());
                self.m(t).condition = Some(left);
                let then = self.expression(0)?;
                self.m(t).then = Some(then);
                if self.cur_is(":") {
                    self.advance(Some(":"), false)?;
                    let e = self.expression(0)?;
                    self.m(t).else_ = Some(e);
                }
                Ok(t)
            }
            Class::Coalesce => {
                self.m(t).typ = Some("condition".into());
                let cond = self.plain();
                let proc_ = self.plain();
                {
                    let p = self.m(proc_);
                    p.typ = Some("variable".into());
                    p.value = SVal::Str("exists".into());
                }
                let cloned = self.deep_clone(left);
                {
                    let c = self.m(cond);
                    c.typ = Some("function".into());
                    c.value = SVal::Str("(".into());
                    c.procedure = Some(proc_);
                    c.arguments = Some(vec![cloned]);
                }
                self.m(t).condition = Some(cond);
                self.m(t).then = Some(left);
                let e = self.expression(0)?;
                self.m(t).else_ = Some(e);
                Ok(t)
            }
            Class::Default => {
                self.m(t).typ = Some("condition".into());
                let cloned = self.deep_clone(left);
                self.m(t).condition = Some(cloned);
                self.m(t).then = Some(left);
                let e = self.expression(0)?;
                self.m(t).else_ = Some(e);
                Ok(t)
            }
            _ => Err(JErr::py("NotImplementedError", "led not implemented")),
        }
    }

    fn led_call(&mut self, t: Id, left: Id) -> JResult<Id> {
        self.m(t).procedure = Some(left);
        self.m(t).typ = Some("function".into());
        let mut arguments = Vec::new();
        if !self.cur_is(")") {
            loop {
                let cur = self.s(self.node);
                if cur.typ_is("operator") && cur.id.as_deref() == Some("?") {
                    self.m(t).typ = Some("partial".into());
                    arguments.push(self.node);
                    self.advance(Some("?"), false)?;
                } else {
                    arguments.push(self.expression(0)?);
                }
                if !self.cur_is(",") {
                    break;
                }
                self.advance(Some(","), false)?;
            }
        }
        self.m(t).arguments = Some(arguments.clone());
        self.advance(Some(")"), true)?;
        let l = self.s(left);
        if l.typ_is("name") && (l.value.is("function") || l.value.is("\u{3bb}")) {
            for arg in &arguments {
                let a = self.s(*arg);
                if !a.typ_is("variable") {
                    return Err(JErr::new("S0208", a.position, a.value.py_str(), None, None));
                }
            }
            self.m(t).typ = Some("lambda".into());
            if self.cur_is("<") {
                let mut depth = 1;
                let mut sig = String::from("<");
                while depth > 0 && !self.cur_is("{") && !self.cur_is("(end)") {
                    let tok = self.advance(None, false)?;
                    let tid = self.s(tok).id.clone();
                    if tid.as_deref() == Some(">") {
                        depth -= 1;
                    } else if tid.as_deref() == Some("<") {
                        depth += 1;
                    }
                    match &self.s(tok).value {
                        SVal::Str(s) => sig.push_str(s),
                        other => {
                            // `sig += tok.value` with a non-str value raises TypeError.
                            let tname = match other {
                                SVal::Num(Num::Float(_)) => "float",
                                SVal::Num(_) => "int",
                                SVal::Bool(_) => "bool",
                                SVal::None => "NoneType",
                                SVal::Regex(_) => "re.Pattern",
                                SVal::Str(_) => "str",
                            };
                            return Err(JErr::type_error(format!(
                                "can only concatenate str (not \"{tname}\") to str"
                            )));
                        }
                    }
                }
                self.advance(Some(">"), false)?;
                let signature = Signature::parse(&sig, None)?;
                self.m(t).signature = Some(Arc::new(signature));
            }
            self.advance(Some("{"), false)?;
            let body = self.expression(0)?;
            self.m(t).body = Some(body);
            self.advance(Some("}"), false)?;
        }
        Ok(t)
    }

    fn object_parser(&mut self, left: Option<Id>) -> JResult<Id> {
        let res = if left.is_some() {
            self.add(Sym::new(
                Class::Infix,
                Some("{"),
                operator_bp("{").unwrap_or(70),
            ))
        } else {
            self.add(Sym::new(Class::Prefix, Some("{"), 0))
        };
        let mut a = Vec::new();
        if !self.cur_is("}") {
            loop {
                let n = self.expression(0)?;
                self.advance(Some(":"), false)?;
                let v = self.expression(0)?;
                a.push((n, v));
                if !self.cur_is(",") {
                    break;
                }
                self.advance(Some(","), false)?;
            }
        }
        self.advance(Some("}"), true)?;
        let r = self.m(res);
        if let Some(l) = left {
            r.lhs = Some(l);
            r.rhs_object = Some(a);
            r.typ = Some("binary".into());
        } else {
            r.lhs_object = Some(a);
            r.typ = Some("unary".into());
        }
        Ok(res)
    }

    fn deep_clone(&mut self, id: Id) -> Id {
        let mut s = self.syms[id].clone();
        let c = |p: &mut Parser, x: Option<Id>| x.map(|v| p.deep_clone(v));
        let cv = |p: &mut Parser, x: Option<Vec<Id>>| {
            x.map(|v| v.into_iter().map(|i| p.deep_clone(i)).collect::<Vec<_>>())
        };
        let cp = |p: &mut Parser, x: Option<Vec<(Id, Id)>>| {
            x.map(|v| {
                v.into_iter()
                    .map(|(a, b)| (p.deep_clone(a), p.deep_clone(b)))
                    .collect::<Vec<_>>()
            })
        };
        s.expression = c(self, s.expression);
        s.seeking_parent = s.seeking_parent.map(|l| {
            let items = self.lists[l].clone();
            let cloned: Vec<Id> = items.into_iter().map(|i| self.deep_clone(i)).collect();
            self.lists.push(cloned);
            self.lists.len() - 1
        });
        s.steps = cv(self, s.steps);
        s.slot = c(self, s.slot);
        s.procedure = c(self, s.procedure);
        s.arguments = cv(self, s.arguments);
        s.body = c(self, s.body);
        s.predicate = cv(self, s.predicate);
        s.stages = cv(self, s.stages);
        s.expr = c(self, s.expr);
        s.group = c(self, s.group);
        s.lhs = c(self, s.lhs);
        s.rhs = c(self, s.rhs);
        s.lhs_object = cp(self, s.lhs_object);
        s.rhs_object = cp(self, s.rhs_object);
        s.rhs_terms = cv(self, s.rhs_terms);
        s.terms = cv(self, s.terms);
        s.condition = c(self, s.condition);
        s.then = c(self, s.then);
        s.else_ = c(self, s.else_);
        s.expressions = cv(self, s.expressions);
        s.pattern = c(self, s.pattern);
        s.update = c(self, s.update);
        s.delete = c(self, s.delete);
        s.ancestor = c(self, s.ancestor);
        self.add(s)
    }

    // ----- post-processing -----

    fn new_list(&mut self, items: Vec<Id>) -> ListId {
        self.lists.push(items);
        self.lists.len() - 1
    }

    fn tail_call_optimize(&mut self, expr: Id) -> Id {
        let typ = self.s(expr).typ.clone();
        match typ.as_deref() {
            Some("function") if self.s(expr).predicate.is_none() => {
                let thunk = self.plain();
                let pos = self.s(expr).position;
                let t = self.m(thunk);
                t.typ = Some("lambda".into());
                t.thunk = true;
                t.arguments = Some(Vec::new());
                t.position = pos;
                t.body = Some(expr);
                thunk
            }
            Some("condition") => {
                if let Some(then) = self.s(expr).then {
                    let n = self.tail_call_optimize(then);
                    self.m(expr).then = Some(n);
                }
                if let Some(e) = self.s(expr).else_ {
                    let n = self.tail_call_optimize(e);
                    self.m(expr).else_ = Some(n);
                }
                expr
            }
            Some("block") => {
                let exprs = self.s(expr).expressions.clone().unwrap_or_default();
                if let Some(last) = exprs.last() {
                    let n = self.tail_call_optimize(*last);
                    if let Some(v) = self.m(expr).expressions.as_mut() {
                        let len = v.len();
                        v[len - 1] = n;
                    }
                }
                expr
            }
            _ => expr,
        }
    }

    fn seek_parent(&mut self, node: Id, slot: Id) -> JResult<Id> {
        let typ = self.s(node).typ.clone().unwrap_or_default();
        let mut slot = slot;
        match typ.as_str() {
            "name" | "wildcard" => {
                self.m(slot).level -= 1;
                if self.s(slot).level == 0 {
                    match self.s(node).ancestor {
                        None => self.m(node).ancestor = Some(slot),
                        Some(anc) => {
                            let idx = self.s(slot).slot_index;
                            let label = self.s(anc).label.clone();
                            let parent = *self
                                .ancestry
                                .get(usize::try_from(idx).unwrap_or(usize::MAX))
                                .ok_or_else(crate::lexer::index_error)?;
                            if let Some(ps) = self.s(parent).slot {
                                self.m(ps).label = label;
                            }
                            self.m(node).ancestor = Some(slot);
                        }
                    }
                    self.m(node).tuple = true;
                }
            }
            "parent" => self.m(slot).level += 1,
            "block" => {
                let exprs = self.s(node).expressions.clone().unwrap_or_default();
                if let Some(last) = exprs.last() {
                    self.m(node).tuple = true;
                    slot = self.seek_parent(*last, slot)?;
                }
            }
            "path" => {
                self.m(node).tuple = true;
                let steps = self.s(node).steps.clone().unwrap_or_default();
                let mut index = steps.len() as i64 - 1;
                slot = self.seek_parent(steps[index as usize], slot)?;
                index -= 1;
                while self.s(slot).level > 0 && index >= 0 {
                    slot = self.seek_parent(steps[index as usize], slot)?;
                    index -= 1;
                }
            }
            _ => {
                let n = self.s(node);
                return Err(JErr::new("S0217", n.position, n.typ.clone(), None, None));
            }
        }
        Ok(slot)
    }

    fn push_ancestry(&mut self, result: Id, value: Option<Id>) {
        let Some(value) = value else { return };
        let v = self.s(value);
        if v.seeking_parent.is_some() || v.typ_is("parent") {
            let slots = match v.seeking_parent {
                Some(l) => l,
                None => self.new_list(Vec::new()),
            };
            if self.s(value).typ_is("parent") {
                if let Some(slot) = self.s(value).slot {
                    self.lists[slots].push(slot);
                }
            }
            match self.s(result).seeking_parent {
                None => self.m(result).seeking_parent = Some(slots),
                Some(l) => {
                    let items = self.lists[slots].clone();
                    self.lists[l].extend(items);
                }
            }
        }
    }

    fn resolve_ancestry(&mut self, path: Id) -> JResult<()> {
        let steps = self.s(path).steps.clone().unwrap_or_default();
        let laststep = steps[steps.len() - 1];
        let slots_list = match self.s(laststep).seeking_parent {
            Some(l) => l,
            None => self.new_list(Vec::new()),
        };
        if self.s(laststep).typ_is("parent") {
            if let Some(slot) = self.s(laststep).slot {
                self.lists[slots_list].push(slot);
            }
        }
        let slots = self.lists[slots_list].clone();
        for slot0 in slots {
            let mut slot = slot0;
            let mut index = steps.len() as i64 - 2;
            while self.s(slot).level > 0 {
                if index < 0 {
                    match self.s(path).seeking_parent {
                        None => {
                            let l = self.new_list(vec![slot]);
                            self.m(path).seeking_parent = Some(l);
                        }
                        Some(l) => self.lists[l].push(slot),
                    }
                    break;
                }
                let mut step = steps[index as usize];
                index -= 1;
                while index >= 0
                    && self.s(step).focus.is_some()
                    && self.s(steps[index as usize]).focus.is_some()
                {
                    step = steps[index as usize];
                    index -= 1;
                }
                slot = self.seek_parent(step, slot)?;
            }
        }
        Ok(())
    }

    fn process(&mut self, expr: Option<Id>) -> JResult<Option<Id>> {
        match expr {
            None => Ok(None),
            Some(e) => self.process_ast(e).map(Some),
        }
    }

    fn req(&mut self, expr: Option<Id>) -> JResult<Id> {
        match expr {
            Some(e) => self.process_ast(e),
            None => Err(JErr::py(
                "AttributeError",
                "'NoneType' object has no attribute 'type'",
            )),
        }
    }

    fn process_ast(&mut self, expr: Id) -> JResult<Id> {
        self.depth += 1;
        if self.depth > MAX_PARSE_DEPTH * 2 {
            return Err(recursion_error());
        }
        let r = self.process_ast_inner(expr);
        self.depth -= 1;
        r
    }

    #[allow(clippy::too_many_lines)]
    fn process_ast_inner(&mut self, expr: Id) -> JResult<Id> {
        let typ = self
            .s(expr)
            .typ
            .clone()
            .unwrap_or_else(|| "(null)".to_string());
        let mut result: Id;
        match typ.as_str() {
            "binary" => {
                let value = self.s(expr).value.py_str().unwrap_or_else(|| "None".into());
                match value.as_str() {
                    "." => {
                        let lstep = self.req(self.s(expr).lhs)?;
                        if self.s(lstep).typ_is("path") {
                            result = lstep;
                        } else {
                            result = self.add(Sym::new(Class::Infix, None, 0));
                            let r = self.m(result);
                            r.typ = Some("path".into());
                            r.steps = Some(vec![lstep]);
                        }
                        if self.s(lstep).typ_is("parent") {
                            let slot = self.s(lstep).slot;
                            let l = self.new_list(slot.into_iter().collect());
                            self.m(result).seeking_parent = Some(l);
                        }
                        let rest = self.req(self.s(expr).rhs)?;
                        if self.s(rest).typ_is("path") {
                            let rs = self.s(rest).steps.clone().unwrap_or_default();
                            self.m(result).steps.get_or_insert_with(Vec::new).extend(rs);
                        } else {
                            if let Some(p) = self.m(rest).predicate.take() {
                                self.m(rest).stages = Some(p);
                            }
                            self.m(result).steps.get_or_insert_with(Vec::new).push(rest);
                        }
                        let steps = self.s(result).steps.clone().unwrap_or_default();
                        for step in &steps {
                            let st = self.s(*step);
                            if st.typ_is("number") || st.typ_is("value") {
                                return Err(JErr::new(
                                    "S0213",
                                    st.position,
                                    st.value.py_str(),
                                    None,
                                    None,
                                ));
                            }
                            if st.typ_is("string") {
                                self.m(*step).typ = Some("name".into());
                            }
                        }
                        if steps.iter().any(|s| self.s(*s).keep_array) {
                            self.m(result).keep_singleton_array = true;
                        }
                        let first = steps[0];
                        if self.s(first).typ_is("unary") && self.s(first).value.is("[") {
                            self.m(first).consarray = true;
                        }
                        let last = steps[steps.len() - 1];
                        if self.s(last).typ_is("unary") && self.s(last).value.is("[") {
                            self.m(last).consarray = true;
                        }
                        self.resolve_ancestry(result)?;
                    }
                    "[" => {
                        result = self.req(self.s(expr).lhs)?;
                        let mut step = result;
                        let mut kind = "predicate";
                        if self.s(result).typ_is("path") {
                            let steps = self.s(result).steps.clone().unwrap_or_default();
                            step = steps[steps.len() - 1];
                            kind = "stages";
                        }
                        if self.s(step).group.is_some() {
                            return Err(JErr::code("S0209", self.s(expr).position));
                        }
                        if kind == "stages" {
                            self.m(step).stages.get_or_insert_with(Vec::new);
                        } else {
                            self.m(step).predicate.get_or_insert_with(Vec::new);
                        }
                        let predicate = self.req(self.s(expr).rhs)?;
                        if let Some(l) = self.s(predicate).seeking_parent {
                            let slots = self.lists[l].clone();
                            for slot in slots {
                                if self.s(slot).level == 1 {
                                    self.seek_parent(step, slot)?;
                                } else {
                                    self.m(slot).level -= 1;
                                }
                            }
                            self.push_ancestry(step, Some(predicate));
                        }
                        let s = self.plain();
                        let pos = self.s(expr).position;
                        {
                            let f = self.m(s);
                            f.typ = Some("filter".into());
                            f.expr = Some(predicate);
                            f.position = pos;
                        }
                        if self.s(expr).keep_array {
                            self.m(step).keep_array = true;
                        }
                        if kind == "stages" {
                            self.m(step).stages.get_or_insert_with(Vec::new).push(s);
                        } else {
                            self.m(step).predicate.get_or_insert_with(Vec::new).push(s);
                        }
                    }
                    "{" => {
                        result = self.req(self.s(expr).lhs)?;
                        if self.s(result).group.is_some() {
                            return Err(JErr::code("S0210", self.s(expr).position));
                        }
                        let g = self.plain();
                        self.m(result).group = Some(g);
                        let pairs = self.s(expr).rhs_object.clone().unwrap_or_default();
                        let mut out = Vec::new();
                        for (k, v) in pairs {
                            let k = self.process_ast(k)?;
                            let v = self.process_ast(v)?;
                            out.push((k, v));
                        }
                        let pos = self.s(expr).position;
                        let gs = self.m(g);
                        gs.lhs_object = Some(out);
                        gs.position = pos;
                    }
                    "^" => {
                        result = self.req(self.s(expr).lhs)?;
                        if !self.s(result).typ_is("path") {
                            let res = self.plain();
                            let r = self.m(res);
                            r.typ = Some("path".into());
                            r.steps = Some(vec![result]);
                            result = res;
                        }
                        let sort_step = self.plain();
                        {
                            let pos = self.s(expr).position;
                            let ss = self.m(sort_step);
                            ss.typ = Some("sort".into());
                            ss.position = pos;
                        }
                        let rhs_terms = self.s(expr).rhs_terms.clone().unwrap_or_default();
                        let mut terms = Vec::new();
                        for term in rhs_terms {
                            let expression = self.req(self.s(term).expression)?;
                            self.push_ancestry(sort_step, Some(expression));
                            let res = self.plain();
                            let desc = self.s(term).descending;
                            let r = self.m(res);
                            r.descending = desc;
                            r.expression = Some(expression);
                            terms.push(res);
                        }
                        self.m(sort_step).terms = Some(terms);
                        self.m(result)
                            .steps
                            .get_or_insert_with(Vec::new)
                            .push(sort_step);
                        self.resolve_ancestry(result)?;
                    }
                    ":=" => {
                        result = self.plain();
                        let (value, pos) = (self.s(expr).value.clone(), self.s(expr).position);
                        {
                            let r = self.m(result);
                            r.typ = Some("bind".into());
                            r.value = value;
                            r.position = pos;
                        }
                        let lhs = self.req(self.s(expr).lhs)?;
                        self.m(result).lhs = Some(lhs);
                        let rhs = self.req(self.s(expr).rhs)?;
                        self.m(result).rhs = Some(rhs);
                        self.push_ancestry(result, Some(rhs));
                    }
                    "@" => {
                        result = self.req(self.s(expr).lhs)?;
                        let mut step = result;
                        if self.s(result).typ_is("path") {
                            let steps = self.s(result).steps.clone().unwrap_or_default();
                            step = steps[steps.len() - 1];
                        }
                        if self.s(step).stages.is_some() || self.s(step).predicate.is_some() {
                            return Err(JErr::code("S0215", self.s(expr).position));
                        }
                        if self.s(step).typ_is("sort") {
                            return Err(JErr::code("S0216", self.s(expr).position));
                        }
                        if self.s(expr).keep_array {
                            self.m(step).keep_array = true;
                        }
                        let focus = self.s(expr).rhs.and_then(|r| self.s(r).value.py_str());
                        self.m(step).focus = focus;
                        self.m(step).tuple = true;
                    }
                    "#" => {
                        result = self.req(self.s(expr).lhs)?;
                        let mut step = result;
                        if self.s(result).typ_is("path") {
                            let steps = self.s(result).steps.clone().unwrap_or_default();
                            step = steps[steps.len() - 1];
                        } else {
                            let res = self.plain();
                            let r = self.m(res);
                            r.typ = Some("path".into());
                            r.steps = Some(vec![result]);
                            result = res;
                            if let Some(p) = self.m(step).predicate.take() {
                                self.m(step).stages = Some(p);
                            }
                        }
                        let name = self.s(expr).rhs.and_then(|r| self.s(r).value.py_str());
                        if self.s(step).stages.is_none() {
                            self.m(step).index_name = name;
                        } else {
                            let res = self.plain();
                            let pos = self.s(expr).position;
                            {
                                let r = self.m(res);
                                r.typ = Some("index".into());
                                r.value = name.map_or(SVal::None, SVal::Str);
                                r.position = pos;
                            }
                            self.m(step).stages.get_or_insert_with(Vec::new).push(res);
                        }
                        self.m(step).tuple = true;
                    }
                    "~>" => {
                        result = self.plain();
                        let (value, pos) = (self.s(expr).value.clone(), self.s(expr).position);
                        {
                            let r = self.m(result);
                            r.typ = Some("apply".into());
                            r.value = value;
                            r.position = pos;
                        }
                        let lhs = self.req(self.s(expr).lhs)?;
                        let rhs = self.req(self.s(expr).rhs)?;
                        let keep = self.s(lhs).keep_array || self.s(rhs).keep_array;
                        let r = self.m(result);
                        r.lhs = Some(lhs);
                        r.rhs = Some(rhs);
                        r.keep_array = keep;
                    }
                    _ => {
                        result = self.add(Sym::new(Class::Infix, None, 0));
                        let (t, value, pos) = (
                            self.s(expr).typ.clone(),
                            self.s(expr).value.clone(),
                            self.s(expr).position,
                        );
                        {
                            let r = self.m(result);
                            r.typ = t;
                            r.value = value;
                            r.position = pos;
                        }
                        let lhs = self.req(self.s(expr).lhs)?;
                        self.m(result).lhs = Some(lhs);
                        let rhs = self.req(self.s(expr).rhs)?;
                        self.m(result).rhs = Some(rhs);
                        self.push_ancestry(result, Some(lhs));
                        self.push_ancestry(result, Some(rhs));
                    }
                }
            }
            "unary" => {
                result = self.plain();
                let (t, value, pos) = (
                    self.s(expr).typ.clone(),
                    self.s(expr).value.clone(),
                    self.s(expr).position,
                );
                {
                    let r = self.m(result);
                    r.typ = t;
                    r.value = value.clone();
                    r.position = pos;
                }
                let vs = value.py_str().unwrap_or_else(|| "None".into());
                if vs == "[" {
                    let items = self.s(expr).expressions.clone().unwrap_or_default();
                    let mut out = Vec::new();
                    for item in items {
                        let v = self.process_ast(item)?;
                        self.push_ancestry(result, Some(v));
                        out.push(v);
                    }
                    self.m(result).expressions = Some(out);
                } else if vs == "{" {
                    let pairs = self.s(expr).lhs_object.clone().unwrap_or_default();
                    let mut out = Vec::new();
                    for (k, v) in pairs {
                        let key = self.process_ast(k)?;
                        self.push_ancestry(result, Some(key));
                        let value = self.process_ast(v)?;
                        self.push_ancestry(result, Some(value));
                        out.push((key, value));
                    }
                    self.m(result).lhs_object = Some(out);
                } else {
                    let e = self.req(self.s(expr).expression)?;
                    self.m(result).expression = Some(e);
                    if vs == "-" && self.s(e).typ_is("number") {
                        result = e;
                        let negated = match &self.s(e).value {
                            SVal::Num(n) => {
                                let f = crate::number::to_f64(&n.to_jv())?;
                                crate::number::convert_f64(-f)?
                            }
                            _ => Num::Int(0),
                        };
                        self.m(result).value = SVal::Num(negated);
                    } else {
                        self.push_ancestry(result, Some(e));
                    }
                }
            }
            "function" | "partial" => {
                result = self.plain();
                let (t, value, pos) = (
                    self.s(expr).typ.clone(),
                    self.s(expr).value.clone(),
                    self.s(expr).position,
                );
                {
                    let r = self.m(result);
                    r.typ = t;
                    r.value = value;
                    r.position = pos;
                }
                let args = self.s(expr).arguments.clone().unwrap_or_default();
                let mut out = Vec::new();
                for arg in args {
                    let a = self.process_ast(arg)?;
                    self.push_ancestry(result, Some(a));
                    out.push(a);
                }
                self.m(result).arguments = Some(out);
                let p = self.req(self.s(expr).procedure)?;
                self.m(result).procedure = Some(p);
            }
            "lambda" => {
                result = self.plain();
                let (args, sig, pos) = (
                    self.s(expr).arguments.clone(),
                    self.s(expr).signature.clone(),
                    self.s(expr).position,
                );
                {
                    let r = self.m(result);
                    r.typ = Some("lambda".into());
                    r.arguments = args;
                    r.signature = sig;
                    r.position = pos;
                }
                let body = self.req(self.s(expr).body)?;
                let body = self.tail_call_optimize(body);
                self.m(result).body = Some(body);
            }
            "condition" => {
                result = self.plain();
                let pos = self.s(expr).position;
                {
                    let r = self.m(result);
                    r.typ = Some("condition".into());
                    r.position = pos;
                }
                let c = self.req(self.s(expr).condition)?;
                self.m(result).condition = Some(c);
                self.push_ancestry(result, Some(c));
                let t = self.req(self.s(expr).then)?;
                self.m(result).then = Some(t);
                self.push_ancestry(result, Some(t));
                if let Some(e) = self.s(expr).else_ {
                    let e = self.process_ast(e)?;
                    self.m(result).else_ = Some(e);
                    self.push_ancestry(result, Some(e));
                }
            }
            "transform" => {
                result = self.plain();
                let pos = self.s(expr).position;
                {
                    let r = self.m(result);
                    r.typ = Some("transform".into());
                    r.position = pos;
                }
                let p = self.req(self.s(expr).pattern)?;
                self.m(result).pattern = Some(p);
                let u = self.req(self.s(expr).update)?;
                self.m(result).update = Some(u);
                let d = self.process(self.s(expr).delete)?;
                self.m(result).delete = d;
            }
            "block" => {
                result = self.plain();
                let pos = self.s(expr).position;
                {
                    let r = self.m(result);
                    r.typ = Some("block".into());
                    r.position = pos;
                }
                let items = self.s(expr).expressions.clone().unwrap_or_default();
                let mut out = Vec::new();
                for item in items {
                    let part = self.process_ast(item)?;
                    self.push_ancestry(result, Some(part));
                    let ps = self.s(part);
                    let cons = ps.consarray
                        || (ps.typ_is("path")
                            && ps.steps.as_ref().is_some_and(|s| self.s(s[0]).consarray));
                    if cons {
                        self.m(result).consarray = true;
                    }
                    out.push(part);
                }
                self.m(result).expressions = Some(out);
            }
            "name" => {
                result = self.plain();
                let keep = self.s(expr).keep_array;
                let r = self.m(result);
                r.typ = Some("path".into());
                r.steps = Some(vec![expr]);
                if keep {
                    r.keep_singleton_array = true;
                }
            }
            "parent" => {
                result = self.plain();
                self.m(result).typ = Some("parent".into());
                let slot = self.plain();
                let label = format!("!{}", self.ancestor_label);
                self.ancestor_label += 1;
                let index = self.ancestor_index;
                self.ancestor_index += 1;
                {
                    let s = self.m(slot);
                    s.label = Some(label);
                    s.level = 1;
                    s.slot_index = index;
                }
                self.m(result).slot = Some(slot);
                self.ancestry.push(result);
            }
            "string" | "number" | "value" | "wildcard" | "descendant" | "variable" | "regex" => {
                result = expr;
            }
            "operator" => {
                let v = self.s(expr).value.py_str().unwrap_or_default();
                if v == "and" || v == "or" || v == "in" {
                    self.m(expr).typ = Some("name".into());
                    result = self.process_ast(expr)?;
                } else if v == "?" {
                    result = expr;
                } else {
                    let s = self.s(expr);
                    return Err(JErr::new("S0201", s.position, s.value.py_str(), None, None));
                }
            }
            _ => {
                let s = self.s(expr);
                let code = if s.id.as_deref() == Some("(end)") {
                    "S0207"
                } else {
                    "S0206"
                };
                return Err(JErr::new(code, s.position, s.value.py_str(), None, None));
            }
        }
        if self.s(expr).keep_array {
            self.m(result).keep_array = true;
        }
        Ok(result)
    }

    // ----- freezing -----

    fn label_of(&self, slot: Option<Id>) -> Option<String> {
        slot.and_then(|s| self.s(s).label.clone())
    }

    fn freeze_opt(&self, id: Option<Id>) -> JResult<Option<Arc<Node>>> {
        id.map(|i| self.freeze(i)).transpose()
    }

    fn freeze_req(&self, id: Option<Id>) -> JResult<Arc<Node>> {
        match id {
            Some(i) => self.freeze(i),
            None => Err(JErr::py(
                "AttributeError",
                "'NoneType' object has no attribute 'type'",
            )),
        }
    }

    fn freeze_list(&self, ids: &Option<Vec<Id>>) -> JResult<Vec<Arc<Node>>> {
        ids.as_deref()
            .unwrap_or_default()
            .iter()
            .map(|i| self.freeze(*i))
            .collect()
    }

    #[allow(clippy::too_many_lines)]
    fn freeze(&self, id: Id) -> JResult<Arc<Node>> {
        let s = self.s(id);
        let typ = s.typ.clone().unwrap_or_default();
        let kind = match typ.as_str() {
            "path" => Kind::Path(self.freeze_list(&s.steps)?),
            "binary" => {
                let v = s.value.py_str().unwrap_or_default();
                let op = BinOp::from_str(&v)
                    .ok_or_else(|| JErr::code(&format!("Unexpected operator {v}"), s.position))?;
                Kind::Binary {
                    op,
                    lhs: self.freeze_req(s.lhs)?,
                    rhs: self.freeze_req(s.rhs)?,
                }
            }
            "unary" => {
                let v = s.value.py_str().unwrap_or_default();
                match v.as_str() {
                    "-" => Kind::Negate(self.freeze_req(s.expression)?),
                    "[" => Kind::Array(self.freeze_list(&s.expressions)?),
                    "{" => {
                        let mut pairs = Vec::new();
                        for (k, val) in s.lhs_object.as_deref().unwrap_or_default() {
                            pairs.push((self.freeze(*k)?, self.freeze(*val)?));
                        }
                        Kind::Object(pairs)
                    }
                    _ => return Err(JErr::code("S0206", s.position)),
                }
            }
            "name" => Kind::Name(s.value.py_str().unwrap_or_else(|| "None".into())),
            "string" => Kind::Str(Arc::from(s.value.py_str().unwrap_or_default().as_str())),
            "number" => match &s.value {
                SVal::Num(n) => Kind::Num(n.clone()),
                _ => Kind::Num(Num::Int(0)),
            },
            "value" => match &s.value {
                SVal::Bool(b) => Kind::Bool(*b),
                _ => Kind::Null,
            },
            "wildcard" => Kind::Wildcard,
            "descendant" => Kind::Descendant,
            "parent" => Kind::Parent {
                label: self.label_of(s.slot).unwrap_or_default(),
            },
            "condition" => Kind::Condition {
                condition: self.freeze_req(s.condition)?,
                then: self.freeze_req(s.then)?,
                otherwise: self.freeze_opt(s.else_)?,
            },
            "block" => Kind::Block(self.freeze_list(&s.expressions)?),
            "bind" => Kind::Bind {
                name: s
                    .lhs
                    .and_then(|l| self.s(l).value.py_str())
                    .unwrap_or_else(|| "None".into()),
                rhs: self.freeze_req(s.rhs)?,
            },
            "regex" => match &s.value {
                SVal::Regex(r) => Kind::Regex(r.clone()),
                _ => return Err(JErr::code("S0206", s.position)),
            },
            "function" => Kind::Function {
                procedure: self.freeze_req(s.procedure)?,
                args: self.freeze_list(&s.arguments)?,
            },
            "partial" => Kind::Partial {
                procedure: self.freeze_req(s.procedure)?,
                args: self.freeze_list(&s.arguments)?,
            },
            "variable" => Kind::Variable(s.value.py_str().unwrap_or_else(|| "None".into())),
            "lambda" => Kind::Lambda {
                params: s
                    .arguments
                    .as_deref()
                    .unwrap_or_default()
                    .iter()
                    .map(|a| self.s(*a).value.py_str().unwrap_or_else(|| "None".into()))
                    .collect(),
                signature: s.signature.clone(),
                body: self.freeze_req(s.body)?,
                thunk: s.thunk,
            },
            "apply" => Kind::Apply {
                lhs: self.freeze_req(s.lhs)?,
                rhs: self.freeze_req(s.rhs)?,
            },
            "transform" => Kind::Transform {
                pattern: self.freeze_req(s.pattern)?,
                update: self.freeze_req(s.update)?,
                delete: self.freeze_opt(s.delete)?,
            },
            "sort" => {
                let mut terms = Vec::new();
                for t in s.terms.as_deref().unwrap_or_default() {
                    let ts = self.s(*t);
                    terms.push(SortTerm {
                        descending: ts.descending,
                        expression: self.freeze_req(ts.expression)?,
                    });
                }
                Kind::Sort(terms)
            }
            "operator" => Kind::Placeholder,
            _ => {
                return Err(JErr::new(
                    "S0206",
                    s.position,
                    Some(typ.clone()),
                    None,
                    None,
                ));
            }
        };
        let predicate = match &s.predicate {
            None => None,
            Some(list) => Some(
                list.iter()
                    .map(|f| self.freeze_req(self.s(*f).expr))
                    .collect::<JResult<Vec<_>>>()?,
            ),
        };
        let stages = match &s.stages {
            None => None,
            Some(list) => {
                let mut out = Vec::new();
                for st in list {
                    let stage = self.s(*st);
                    if stage.typ_is("index") {
                        out.push(Stage::Index {
                            name: stage.value.py_str().unwrap_or_else(|| "None".into()),
                        });
                    } else {
                        out.push(Stage::Filter {
                            expr: self.freeze_req(stage.expr)?,
                        });
                    }
                }
                Some(out)
            }
        };
        let group = match s.group {
            None => None,
            Some(g) => {
                let gs = self.s(g);
                let mut pairs = Vec::new();
                for (k, v) in gs.lhs_object.as_deref().unwrap_or_default() {
                    pairs.push((self.freeze(*k)?, self.freeze(*v)?));
                }
                Some(Group {
                    pairs,
                    position: gs.position,
                })
            }
        };
        Ok(Arc::new(Node {
            kind,
            position: s.position,
            value: s.value.py_str(),
            keep_array: s.keep_array,
            predicate,
            stages,
            group,
            focus: s.focus.clone(),
            index: s.index_name.clone(),
            tuple: s.tuple,
            ancestor: self.label_of(s.ancestor),
            consarray: s.consarray,
            keep_singleton_array: s.keep_singleton_array,
        }))
    }
}

/// Parse an expression into its post-processed tree.
pub(crate) fn parse(source: &str) -> JResult<Arc<Node>> {
    let mut p = Parser::new(source);
    p.advance(None, false)?;
    let expr = p.expression(0)?;
    if !p.cur_is("(end)") {
        let n = p.s(p.node);
        return Err(JErr::new("S0201", n.position, n.value.py_str(), None, None));
    }
    p.depth = 0;
    let expr = p.process_ast(expr)?;
    let e = p.s(expr);
    if e.typ_is("parent") || e.seeking_parent.is_some() {
        return Err(JErr::new("S0217", e.position, e.typ.clone(), None, None));
    }
    p.freeze(expr)
}
