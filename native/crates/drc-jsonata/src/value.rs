//! Runtime value model.
//!
//! The reference implementation evaluates over Python objects. Its observable
//! behavior depends on distinctions that plain JSON does not have, which this
//! model keeps:
//!
//! * `None` (undefined, also JSON `null` in input data) versus the `NULL_VALUE`
//!   sentinel produced by the `null` literal and by looking up a key whose value
//!   is `null`;
//! * `int` (exact, unbounded) versus `float`;
//! * plain `list` (input data and some function results) versus `JList` with its
//!   `sequence`, `outer_wrapper`, `tuple_stream`, `keep_singleton` and `cons` flags;
//! * object identity of containers (mutated in place by transforms and flags).

use std::cell::{Cell, RefCell};
use std::collections::HashMap;
use std::rc::Rc;
use std::sync::Arc;

use indexmap::IndexMap;

use crate::ast::Node;
use crate::bigint::BigInt;
use crate::functions::Builtin;
use crate::regex::{JRegex, RegexIter};
use crate::signature::Signature;

pub(crate) type ObjMap = IndexMap<Arc<str>, JV, ahash::RandomState>;

pub(crate) fn new_obj_map() -> ObjMap {
    ObjMap::with_hasher(ahash::RandomState::new())
}

/// Numeric constant (literals in the AST).
#[derive(Debug, Clone)]
pub(crate) enum Num {
    Int(i64),
    Big(Arc<BigInt>),
    Float(f64),
}

impl Num {
    pub fn to_jv(&self) -> JV {
        match self {
            Num::Int(i) => JV::Int(*i),
            Num::Big(b) => JV::Big(b.clone()),
            Num::Float(f) => JV::Float(*f),
        }
    }
}

pub(crate) const F_SEQUENCE: u8 = 1;
pub(crate) const F_OUTER: u8 = 2;
pub(crate) const F_TUPLE: u8 = 4;
pub(crate) const F_KEEP: u8 = 8;
pub(crate) const F_CONS: u8 = 16;

/// A list. `jlist` distinguishes `Utils.JList` from a plain Python `list`.
pub(crate) struct JArr {
    pub items: Vec<JV>,
    pub jlist: bool,
    flags: Cell<u8>,
}

impl JArr {
    pub fn flag(&self, f: u8) -> bool {
        self.jlist && self.flags.get() & f != 0
    }

    pub fn set_flag(&self, f: u8, on: bool) {
        if !self.jlist {
            return;
        }
        let cur = self.flags.get();
        self.flags.set(if on { cur | f } else { cur & !f });
    }

    pub fn len(&self) -> usize {
        self.items.len()
    }

    pub fn is_empty(&self) -> bool {
        self.items.is_empty()
    }
}

impl Drop for JArr {
    fn drop(&mut self) {
        drop_iteratively(std::mem::take(&mut self.items));
    }
}

/// A dict (insertion ordered, mutable in place).
pub(crate) struct JObj {
    pub map: RefCell<ObjMap>,
}

impl Drop for JObj {
    fn drop(&mut self) {
        let map = std::mem::take(self.map.get_mut());
        drop_iteratively(map.into_values().collect());
    }
}

/// Drop nested containers without recursion (deeply nested values are legal).
fn drop_iteratively(mut stack: Vec<JV>) {
    while let Some(v) = stack.pop() {
        match v {
            JV::Arr(rc) => {
                if let Ok(mut arr) = Rc::try_unwrap(rc) {
                    stack.append(&mut arr.items);
                }
            }
            JV::Obj(rc) => {
                if let Ok(mut obj) = Rc::try_unwrap(rc) {
                    let map = std::mem::take(obj.map.get_mut());
                    stack.extend(map.into_values());
                }
            }
            _ => {}
        }
    }
}

/// Body of a lambda: an expression, or a native function (partial application).
pub(crate) enum LambdaBody {
    Ast(Arc<Node>),
    Native(Rc<Func>),
}

pub(crate) struct Lambda {
    pub params: Vec<String>,
    pub signature: Option<Arc<Signature>>,
    pub body: LambdaBody,
    pub input: JV,
    pub env: Rc<Frame>,
    pub thunk: bool,
    pub native_args: Option<Vec<String>>,
}

/// Function-like values.
pub(crate) enum Func {
    /// `Parser.Symbol` with `_jsonata_lambda`.
    Lambda(Lambda),
    /// `JNativeFunction`.
    Native(&'static Builtin),
    /// `JFunction(Transformer, "<(oa):o>")`.
    Transform { node: Arc<Node>, env: Rc<Frame> },
    /// `JLambda` returned as `next` by a regex match closure.
    Next(RefCell<RegexIter>),
    /// A compiled regular expression (`re.Pattern`).
    Regex(Arc<JRegex>),
}

/// Variable bindings (`Jsonata.Frame`).
pub(crate) struct Frame {
    pub bindings: RefCell<HashMap<String, JV>>,
    pub parent: Option<Rc<Frame>>,
    /// `Frame.is_parallel_call` (consulted by the depth limit).
    pub is_parallel_call: Cell<bool>,
}

impl Frame {
    pub fn bind(&self, name: &str, value: JV) {
        self.bindings.borrow_mut().insert(name.to_string(), value);
    }
}

/// A runtime value.
#[derive(Clone)]
pub(crate) enum JV {
    /// Python `None`.
    Undef,
    /// `Utils.NULL_VALUE`.
    Null,
    Bool(bool),
    Int(i64),
    Big(Arc<BigInt>),
    Float(f64),
    Str(Arc<str>),
    Arr(Rc<JArr>),
    Obj(Rc<JObj>),
    Func(Rc<Func>),
}

impl std::fmt::Debug for JV {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.py_repr())
    }
}

impl JV {
    pub fn str(s: &str) -> JV {
        JV::Str(Arc::from(s))
    }

    pub fn string(s: String) -> JV {
        JV::Str(Arc::from(s))
    }

    fn arr(items: Vec<JV>, jlist: bool, flags: u8) -> JV {
        JV::Arr(Rc::new(JArr {
            items,
            jlist,
            flags: Cell::new(flags),
        }))
    }

    /// `Utils.create_sequence()` / `create_sequence_from_iter`.
    pub fn seq(items: Vec<JV>) -> JV {
        Self::arr(items, true, F_SEQUENCE)
    }

    /// `Utils.JList(items)` without flags.
    pub fn jlist(items: Vec<JV>) -> JV {
        Self::arr(items, true, 0)
    }

    pub fn jlist_flags(items: Vec<JV>, flags: u8) -> JV {
        Self::arr(items, true, flags)
    }

    /// A plain Python `list`.
    pub fn list(items: Vec<JV>) -> JV {
        Self::arr(items, false, 0)
    }

    pub fn obj(map: ObjMap) -> JV {
        JV::Obj(Rc::new(JObj {
            map: RefCell::new(map),
        }))
    }

    pub fn func(f: Func) -> JV {
        JV::Func(Rc::new(f))
    }

    pub fn is_undef(&self) -> bool {
        matches!(self, JV::Undef)
    }

    pub fn as_str(&self) -> Option<&str> {
        match self {
            JV::Str(s) => Some(s),
            _ => None,
        }
    }

    /// `isinstance(v, (int, float)) and not isinstance(v, bool)`.
    pub fn is_number(&self) -> bool {
        matches!(self, JV::Int(_) | JV::Big(_) | JV::Float(_))
    }

    pub fn is_jlist(&self) -> bool {
        matches!(self, JV::Arr(a) if a.jlist)
    }

    /// `Utils.is_sequence`.
    pub fn is_sequence(&self) -> bool {
        matches!(self, JV::Arr(a) if a.flag(F_SEQUENCE))
    }

    pub fn has_flag(&self, f: u8) -> bool {
        matches!(self, JV::Arr(a) if a.flag(f))
    }

    pub fn is_tuple_stream(&self) -> bool {
        self.has_flag(F_TUPLE)
    }

    /// `Functions.is_lambda`.
    pub fn is_lambda(&self) -> bool {
        matches!(self, JV::Func(f) if matches!(**f, Func::Lambda(_)))
    }

    pub fn is_function_like(&self) -> bool {
        matches!(self, JV::Func(_))
    }

    /// Items of a list value (empty for non-lists).
    pub fn items(&self) -> &[JV] {
        match self {
            JV::Arr(a) => &a.items,
            _ => &[],
        }
    }

    /// Python truthiness (`bool(value)`).
    pub fn py_truthy(&self) -> bool {
        match self {
            JV::Undef => false,
            JV::Null | JV::Func(_) => true,
            JV::Bool(b) => *b,
            JV::Int(i) => *i != 0,
            JV::Big(_) => true,
            JV::Float(f) => *f != 0.0,
            JV::Str(s) => !s.is_empty(),
            JV::Arr(a) => !a.is_empty(),
            JV::Obj(o) => !o.map.borrow().is_empty(),
        }
    }

    /// `type(value).__name__`.
    pub fn py_type_name(&self) -> &'static str {
        match self {
            JV::Undef => "NoneType",
            JV::Null => "NullValue",
            JV::Bool(_) => "bool",
            JV::Int(_) | JV::Big(_) => "int",
            JV::Float(_) => "float",
            JV::Str(_) => "str",
            JV::Arr(a) => {
                if a.jlist {
                    "JList"
                } else {
                    "list"
                }
            }
            JV::Obj(_) => "dict",
            JV::Func(f) => match **f {
                Func::Lambda(_) => "Symbol",
                Func::Native(_) => "JNativeFunction",
                Func::Transform { .. } => "JFunction",
                Func::Next(_) => "JLambda",
                Func::Regex(_) => "Pattern",
            },
        }
    }

    /// Python `str(value)`.
    pub fn py_str(&self) -> String {
        match self {
            JV::Str(s) => s.to_string(),
            _ => self.py_repr(),
        }
    }

    /// Python `repr(value)`.
    pub fn py_repr(&self) -> String {
        let mut out = String::new();
        self.write_repr(&mut out, 0);
        out
    }

    fn write_repr(&self, out: &mut String, depth: usize) {
        if depth > 200 {
            out.push_str("...");
            return;
        }
        match self {
            JV::Undef => out.push_str("None"),
            JV::Null => out.push_str("null"),
            JV::Bool(true) => out.push_str("True"),
            JV::Bool(false) => out.push_str("False"),
            JV::Int(i) => out.push_str(&i.to_string()),
            JV::Big(b) => out.push_str(&b.to_string()),
            JV::Float(f) => out.push_str(&drc_core::pyfloat::repr(*f)),
            JV::Str(s) => out.push_str(&drc_core::pystr::repr(s)),
            JV::Arr(a) => {
                out.push('[');
                for (i, item) in a.items.iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    item.write_repr(out, depth + 1);
                }
                out.push(']');
            }
            JV::Obj(o) => {
                out.push('{');
                for (i, (k, v)) in o.map.borrow().iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    out.push_str(&drc_core::pystr::repr(k));
                    out.push_str(": ");
                    v.write_repr(out, depth + 1);
                }
                out.push('}');
            }
            JV::Func(f) => match &**f {
                Func::Regex(r) => {
                    out.push_str("re.compile(");
                    out.push_str(&drc_core::pystr::repr(r.source()));
                    let mut flags = Vec::new();
                    if r.ignore_case() {
                        flags.push("re.IGNORECASE");
                    }
                    if r.multiline() {
                        flags.push("re.MULTILINE");
                    }
                    if !flags.is_empty() {
                        out.push_str(", ");
                        out.push_str(&flags.join("|"));
                    }
                    out.push(')');
                }
                _ => {
                    out.push('<');
                    out.push_str(self.py_type_name());
                    out.push_str(" object>");
                }
            },
        }
    }

    /// Error-message argument: `None` renders as "undefined".
    pub fn arg(&self) -> Option<String> {
        if self.is_undef() {
            None
        } else {
            Some(self.py_str())
        }
    }
}

/// Exact comparison of Python numbers (`int` vs `float` compares exactly).
pub(crate) fn num_cmp(a: &JV, b: &JV) -> Option<std::cmp::Ordering> {
    use std::cmp::Ordering;
    match (a, b) {
        (JV::Int(x), JV::Int(y)) => Some(x.cmp(y)),
        (JV::Float(x), JV::Float(y)) => x.partial_cmp(y),
        (JV::Int(_) | JV::Big(_), JV::Int(_) | JV::Big(_)) => Some(to_big(a).cmp(&to_big(b))),
        (JV::Float(_), _) => num_cmp(b, a).map(Ordering::reverse),
        (JV::Int(_) | JV::Big(_), JV::Float(f)) => {
            if f.is_nan() {
                return None;
            }
            if f.is_infinite() {
                return Some(if *f > 0.0 {
                    Ordering::Less
                } else {
                    Ordering::Greater
                });
            }
            let fl = f.floor();
            let ib = to_big(a);
            let fb = BigInt::from_f64_integral(fl);
            match ib.cmp(&fb) {
                Ordering::Equal => Some(if fl == *f {
                    Ordering::Equal
                } else {
                    Ordering::Less
                }),
                o => Some(o),
            }
        }
        _ => None,
    }
}

pub(crate) fn to_big(v: &JV) -> BigInt {
    match v {
        JV::Int(i) => BigInt::from_i64(*i),
        JV::Big(b) => (**b).clone(),
        _ => BigInt::zero(),
    }
}

fn bool_as_int(v: &JV) -> Option<JV> {
    match v {
        JV::Bool(b) => Some(JV::Int(i64::from(*b))),
        JV::Int(_) | JV::Big(_) | JV::Float(_) => Some(v.clone()),
        _ => None,
    }
}

fn same_func(a: &Rc<Func>, b: &Rc<Func>) -> bool {
    if Rc::ptr_eq(a, b) {
        return true;
    }
    match (&**a, &**b) {
        (Func::Native(x), Func::Native(y)) => std::ptr::eq(*x, *y),
        // re.Pattern equality compares pattern text and flags.
        (Func::Regex(x), Func::Regex(y)) => {
            x.source() == y.source()
                && x.ignore_case() == y.ignore_case()
                && x.multiline() == y.multiline()
        }
        _ => false,
    }
}

/// Python `a == b`.
pub(crate) fn py_eq(a: &JV, b: &JV) -> bool {
    match (a, b) {
        (JV::Undef, JV::Undef) | (JV::Null, JV::Null) => true,
        (JV::Str(x), JV::Str(y)) => x == y,
        (JV::Arr(x), JV::Arr(y)) => {
            Rc::ptr_eq(x, y)
                || (x.items.len() == y.items.len()
                    && x.items
                        .iter()
                        .zip(y.items.iter())
                        .all(|(p, q)| identical(p, q) || py_eq(p, q)))
        }
        (JV::Obj(x), JV::Obj(y)) => {
            if Rc::ptr_eq(x, y) {
                return true;
            }
            let xm = x.map.borrow();
            let ym = y.map.borrow();
            xm.len() == ym.len()
                && xm
                    .iter()
                    .all(|(k, v)| ym.get(k).is_some_and(|w| identical(v, w) || py_eq(v, w)))
        }
        (JV::Func(x), JV::Func(y)) => same_func(x, y),
        _ => match (bool_as_int(a), bool_as_int(b)) {
            (Some(x), Some(y)) => num_cmp(&x, &y) == Some(std::cmp::Ordering::Equal),
            _ => false,
        },
    }
}

/// Python `is` for the identity shortcut of container comparison.
fn identical(a: &JV, b: &JV) -> bool {
    match (a, b) {
        (JV::Arr(x), JV::Arr(y)) => Rc::ptr_eq(x, y),
        (JV::Obj(x), JV::Obj(y)) => Rc::ptr_eq(x, y),
        (JV::Func(x), JV::Func(y)) => Rc::ptr_eq(x, y),
        (JV::Undef, JV::Undef) | (JV::Null, JV::Null) => true,
        _ => false,
    }
}

/// `Utils.is_deep_equal`.
pub(crate) fn deep_equal(a: &JV, b: &JV) -> bool {
    match (a, b) {
        (JV::Arr(x), JV::Arr(y)) => {
            x.items.len() == y.items.len()
                && x.items
                    .iter()
                    .zip(y.items.iter())
                    .all(|(p, q)| deep_equal(p, q))
        }
        (JV::Obj(x), JV::Obj(y)) => {
            let xm = x.map.borrow();
            let ym = y.map.borrow();
            xm.len() == ym.len()
                && xm.keys().all(|k| ym.contains_key(k))
                && xm
                    .iter()
                    .all(|(k, v)| ym.get(k).is_some_and(|w| deep_equal(v, w)))
        }
        _ => {
            if py_eq(a, b) {
                matches!(a, JV::Bool(_)) == matches!(b, JV::Bool(_))
            } else {
                false
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_equality() {
        assert!(py_eq(&JV::Int(1), &JV::Float(1.0)));
        assert!(py_eq(&JV::Bool(true), &JV::Int(1)));
        assert!(!deep_equal(&JV::Bool(true), &JV::Int(1)));
        assert!(!py_eq(&JV::Undef, &JV::Null));
        let big = JV::Big(Arc::new(BigInt::parse("9007199254740993").unwrap()));
        assert!(!py_eq(&big, &JV::Float(9_007_199_254_740_992.0)));
        assert_eq!(
            num_cmp(&big, &JV::Float(9_007_199_254_740_992.0)),
            Some(std::cmp::Ordering::Greater)
        );
        assert_eq!(
            num_cmp(&JV::Float(1.5), &JV::Int(1)),
            Some(std::cmp::Ordering::Greater)
        );
    }

    #[test]
    fn python_repr() {
        let v = JV::list(vec![
            JV::Int(1),
            JV::str("a"),
            JV::Undef,
            JV::Null,
            JV::Bool(true),
            JV::Float(0.5),
        ]);
        assert_eq!(v.py_str(), "[1, 'a', None, null, True, 0.5]");
    }

    #[test]
    fn deep_values_drop_without_recursion() {
        let mut v = JV::list(vec![]);
        for _ in 0..200_000 {
            v = JV::list(vec![v]);
        }
        drop(v);
    }
}
