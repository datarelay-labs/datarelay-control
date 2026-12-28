//! Expression evaluator (port of `Jsonata._eval` and friends).

use std::cell::{Cell, RefCell};
use std::collections::HashMap;
use std::rc::Rc;
use std::sync::{Arc, LazyLock};
use std::time::Instant;

use crate::ast::{BinOp, Group, Kind, Node, SortTerm, Stage};
use crate::error::{JErr, JResult};
use crate::functions::{self, Builtin};
use crate::number::{self, convert_float, is_numeric, to_f64};
use crate::regex::{RegexIter, char_index};
use crate::value::{
    F_CONS, F_KEEP, F_OUTER, F_SEQUENCE, F_TUPLE, Frame, Func, JV, Lambda, LambdaBody, deep_equal,
    new_obj_map, num_cmp, py_eq,
};

/// Internal marker: the caller's thread stack budget is exhausted.
pub(crate) const STACK_EXHAUSTED: &str = "__drc_jsonata_stack__";

/// Limits applied while evaluating.
#[derive(Debug, Clone, Copy)]
pub(crate) struct Limits {
    /// Timebox depth (counted like the reference implementation's Timebox).
    pub max_depth: Option<usize>,
    pub timeout_ms: Option<u64>,
    /// Stack bytes the evaluation may use on the current thread.
    pub stack_budget: usize,
    /// Whether exhausting the stack budget is reported as D1011 (else retried elsewhere).
    pub stack_is_final: bool,
}

fn stack_pointer() -> usize {
    let marker = 0u8;
    std::hint::black_box(&marker) as *const u8 as usize
}

static CHAIN_AST: LazyLock<Arc<Node>> = LazyLock::new(|| {
    crate::parser::parse("function($f, $g) { function($x){ $g($f($x)) } }")
        .expect("chain expression parses")
});

static NATIVE_PARTIAL_CACHE: LazyLock<std::sync::Mutex<HashMap<usize, Arc<Node>>>> =
    LazyLock::new(|| std::sync::Mutex::new(HashMap::new()));

pub(crate) struct Ev {
    frames: RefCell<Vec<Rc<Frame>>>,
    natives: RefCell<HashMap<&'static str, Rc<Func>>>,
    pub timestamp: i64,
    depth: Cell<usize>,
    limits: Limits,
    started: Instant,
    ticks: Cell<u32>,
    stack_base: usize,
    applies: Cell<u64>,
    pub cur_input: RefCell<JV>,
    pub cur_env: RefCell<Rc<Frame>>,
    pub rng: Cell<u64>,
}

impl Ev {
    pub fn new(limits: Limits, timestamp: i64, root: Rc<Frame>) -> Self {
        let seed =
            (timestamp as u64) ^ 0x9E37_79B9_7F4A_7C15 ^ (stack_pointer() as u64).rotate_left(17);
        Ev {
            frames: RefCell::new(vec![root.clone()]),
            natives: RefCell::new(HashMap::new()),
            timestamp,
            depth: Cell::new(0),
            limits,
            started: Instant::now(),
            ticks: Cell::new(0),
            stack_base: stack_pointer(),
            applies: Cell::new(0),
            cur_input: RefCell::new(JV::Undef),
            cur_env: RefCell::new(root),
            rng: Cell::new(seed | 1),
        }
    }

    /// Break reference cycles between frames and closures.
    pub fn release(&self) {
        let frames = std::mem::take(&mut *self.frames.borrow_mut());
        for f in &frames {
            let b = std::mem::take(&mut *f.bindings.borrow_mut());
            drop(b);
        }
        self.natives.borrow_mut().clear();
        *self.cur_input.borrow_mut() = JV::Undef;
    }

    pub fn create_frame(&self, parent: Option<Rc<Frame>>) -> Rc<Frame> {
        let f = Rc::new(Frame {
            bindings: RefCell::new(HashMap::new()),
            parent,
            is_parallel_call: Cell::new(false),
        });
        self.frames.borrow_mut().push(f.clone());
        f
    }

    fn frame_from_tuple(&self, env: &Rc<Frame>, tuple: &JV) -> Rc<Frame> {
        let frame = self.create_frame(Some(env.clone()));
        if let JV::Obj(o) = tuple {
            for (k, v) in o.map.borrow().iter() {
                frame.bind(k, v.clone());
            }
        }
        frame
    }

    pub fn native(&self, b: &'static Builtin) -> JV {
        let f = self
            .natives
            .borrow_mut()
            .entry(b.name)
            .or_insert_with(|| Rc::new(Func::Native(b)))
            .clone();
        JV::Func(f)
    }

    /// `Frame.lookup` (the static frame holds the built-in functions).
    pub fn lookup(&self, env: &Rc<Frame>, name: &str) -> JV {
        let mut cur = Some(env.clone());
        while let Some(f) = cur {
            if let Some(v) = f.bindings.borrow().get(name) {
                return v.clone();
            }
            cur = f.parent.clone();
        }
        match functions::builtin(name) {
            Some(b) => self.native(b),
            None => JV::Undef,
        }
    }

    pub fn count_apply(&self) {
        self.applies.set(self.applies.get() + 1);
    }

    fn check_stack(&self) -> JResult<()> {
        let used = self.stack_base.saturating_sub(stack_pointer());
        if used > self.limits.stack_budget {
            if self.limits.stack_is_final {
                // With a depth limit configured the reference reports D1011;
                // without one, Python's own recursion limit fires first.
                if self.limits.max_depth.is_some() {
                    return Err(JErr::code("D1011", -1));
                }
                return Err(JErr::py(
                    "RecursionError",
                    "maximum recursion depth exceeded",
                ));
            }
            return Err(JErr::py(STACK_EXHAUSTED, "stack budget exhausted"));
        }
        Ok(())
    }

    /// `Timebox.check_runaway`.
    fn check_runaway(&self, force_time: bool) -> JResult<()> {
        if let Some(max) = self.limits.max_depth {
            if self.depth.get() > max {
                return Err(JErr::code("D1011", -1));
            }
        }
        let t = self.ticks.get().wrapping_add(1);
        self.ticks.set(t);
        if force_time || t % 32 == 0 {
            if let Some(ms) = self.limits.timeout_ms {
                if self.started.elapsed().as_millis() > u128::from(ms) {
                    return Err(JErr::with1("D1012", -1, ms.to_string()));
                }
            }
        }
        Ok(())
    }

    /// `Jsonata.eval`: evaluate and restore the per-thread input/environment.
    ///
    /// The depth bookkeeping mirrors the reference `Timebox` callbacks, which read
    /// `env.is_parallel_call` on entry and again on (successful) exit.
    pub fn eval(&self, expr: &Arc<Node>, input: &JV, env: &Rc<Frame>) -> JResult<JV> {
        self.check_stack()?;
        let saved_input = self.cur_input.replace(input.clone());
        let saved_env = self.cur_env.replace(env.clone());
        let mut r = Ok(());
        if !env.is_parallel_call.get() {
            self.depth.set(self.depth.get() + 1);
            r = self.check_runaway(false);
        }
        let mut r = r.and_then(|()| self.eval_inner(expr, input, env));
        if r.is_ok() && !env.is_parallel_call.get() {
            self.depth.set(self.depth.get().saturating_sub(1));
            if let Err(e) = self.check_runaway(false) {
                r = Err(e);
            }
        }
        *self.cur_input.borrow_mut() = saved_input;
        *self.cur_env.borrow_mut() = saved_env;
        r
    }

    fn eval_inner(&self, expr: &Arc<Node>, input: &JV, env: &Rc<Frame>) -> JResult<JV> {
        let mut result = match &expr.kind {
            Kind::Path(_) => self.evaluate_path(expr, input, env)?,
            Kind::Binary { op, lhs, rhs } => {
                self.evaluate_binary(expr, *op, lhs, rhs, input, env)?
            }
            Kind::Negate(e) => {
                let v = self.eval(e, input, env)?;
                if v.is_undef() {
                    JV::Undef
                } else if is_numeric(&v)? {
                    convert_float(-to_f64(&v)?)?
                } else {
                    return Err(JErr::new(
                        "D1002",
                        expr.position,
                        expr.value.clone(),
                        v.arg(),
                        None,
                    ));
                }
            }
            Kind::Array(items) => self.evaluate_array(expr, items, input, env)?,
            Kind::Object(pairs) => self.evaluate_group(pairs, expr.position, input, env)?,
            Kind::Name(name) => lookup_field(input, name),
            Kind::Str(s) => JV::Str(Arc::from(&**s)),
            Kind::Num(n) => n.to_jv(),
            Kind::Bool(b) => JV::Bool(*b),
            Kind::Null => JV::Null,
            Kind::Wildcard => self.evaluate_wildcard(input),
            Kind::Descendant => evaluate_descendants(input),
            Kind::Parent { label } => self.lookup(env, label),
            Kind::Condition {
                condition,
                then,
                otherwise,
            } => {
                let c = self.eval(condition, input, env)?;
                if boolize(&c) {
                    self.eval(then, input, env)?
                } else if let Some(o) = otherwise {
                    self.eval(o, input, env)?
                } else {
                    JV::Undef
                }
            }
            Kind::Block(exprs) => {
                let frame = self.create_frame(Some(env.clone()));
                let mut result = JV::Undef;
                for e in exprs {
                    result = self.eval(e, input, &frame)?;
                }
                result
            }
            Kind::Bind { name, rhs } => {
                let v = self.eval(rhs, input, env)?;
                env.bind(name, v.clone());
                v
            }
            Kind::Regex(r) => JV::func(Func::Regex(r.clone())),
            Kind::Function { .. } => self.evaluate_function(expr, input, env, None)?,
            Kind::Variable(name) => {
                if name.is_empty() {
                    match input {
                        JV::Arr(a) if a.flag(F_OUTER) => {
                            a.items.first().cloned().ok_or_else(index_out_of_range)?
                        }
                        _ => input.clone(),
                    }
                } else {
                    self.lookup(env, name)
                }
            }
            Kind::Lambda {
                params,
                signature,
                body,
                thunk,
            } => JV::func(Func::Lambda(Lambda {
                params: params.clone(),
                signature: signature.clone(),
                body: LambdaBody::Ast(body.clone()),
                input: input.clone(),
                env: env.clone(),
                thunk: *thunk,
                native_args: None,
            })),
            Kind::Partial { procedure, args } => {
                self.evaluate_partial(expr, procedure, args, input, env)?
            }
            Kind::Apply { lhs, rhs } => self.evaluate_apply(expr, lhs, rhs, input, env)?,
            Kind::Transform { .. } => JV::func(Func::Transform {
                node: expr.clone(),
                env: env.clone(),
            }),
            Kind::Sort(_) | Kind::Placeholder => JV::Undef,
        };
        if let Some(preds) = &expr.predicate {
            for p in preds {
                result = self.evaluate_filter(p, &result, env)?;
            }
        }
        if !expr.is_path() {
            if let Some(g) = &expr.group {
                result = self.evaluate_group_expression(g, &result, env)?;
            }
        }
        if let JV::Arr(a) = &result {
            if a.flag(F_SEQUENCE) && !a.flag(F_TUPLE) {
                if expr.keep_array {
                    a.set_flag(F_KEEP, true);
                }
                if a.is_empty() {
                    return Ok(JV::Undef);
                }
                if a.len() == 1 && !a.flag(F_KEEP) {
                    return Ok(a.items[0].clone());
                }
            }
        }
        Ok(result)
    }

    // ----- paths -----

    fn evaluate_path(&self, expr: &Arc<Node>, input: &JV, env: &Rc<Frame>) -> JResult<JV> {
        let Kind::Path(steps) = &expr.kind else {
            return Ok(JV::Undef);
        };
        let mut input_sequence = match input {
            JV::Arr(_) if !matches!(steps[0].kind, Kind::Variable(_)) => input.clone(),
            _ => JV::seq(vec![input.clone()]),
        };
        let mut result_sequence = JV::Undef;
        let mut is_tuple_stream = false;
        let mut tuple_bindings = JV::Undef;
        let last = steps.len() - 1;
        for (ii, step) in steps.iter().enumerate() {
            if step.tuple {
                is_tuple_stream = true;
            }
            if ii == 0 && step.consarray {
                result_sequence = self.eval(step, &input_sequence, env)?;
            } else if is_tuple_stream {
                tuple_bindings =
                    self.evaluate_tuple_step(step, &input_sequence, &tuple_bindings, env)?;
            } else {
                result_sequence = self.evaluate_step(step, &input_sequence, env, ii == last)?;
            }
            if !is_tuple_stream && !result_sequence.py_truthy() {
                break;
            }
            if step.focus.is_none() {
                input_sequence = result_sequence.clone();
            }
        }
        if is_tuple_stream {
            if expr.tuple {
                result_sequence = tuple_bindings.clone();
            } else {
                let mut out = Vec::new();
                for b in py_iter(&tuple_bindings)? {
                    out.push(dict_get(&b, "@")?);
                }
                result_sequence = JV::seq(out);
            }
        }
        if expr.keep_singleton_array {
            if !result_sequence.is_jlist() {
                result_sequence = JV::jlist(py_iter(&result_sequence)?);
            }
            if let JV::Arr(a) = &result_sequence {
                if a.flag(F_CONS) && !a.flag(F_SEQUENCE) {
                    result_sequence = JV::seq(vec![result_sequence.clone()]);
                }
            }
            if let JV::Arr(a) = &result_sequence {
                a.set_flag(F_KEEP, true);
            }
        }
        if let Some(g) = &expr.group {
            let data = if is_tuple_stream {
                tuple_bindings
            } else {
                result_sequence
            };
            result_sequence = self.evaluate_group_expression(g, &data, env)?;
        }
        Ok(result_sequence)
    }

    fn evaluate_step(
        &self,
        step: &Arc<Node>,
        input: &JV,
        env: &Rc<Frame>,
        last_step: bool,
    ) -> JResult<JV> {
        if let Kind::Sort(terms) = &step.kind {
            let mut result = self.evaluate_sort_expression(step, terms, input, env)?;
            if let Some(stages) = &step.stages {
                result = self.evaluate_stages(stages, result, env)?;
            }
            return Ok(result);
        }
        let mut result: Vec<JV> = Vec::new();
        for inp in py_iter(input)? {
            let mut res = self.eval(step, &inp, env)?;
            if let Some(stages) = &step.stages {
                for stage in stages {
                    match stage {
                        Stage::Filter { expr } => res = self.evaluate_filter(expr, &res, env)?,
                        Stage::Index { .. } => {
                            return Err(JErr::py(
                                "AttributeError",
                                "'NoneType' object has no attribute 'type'",
                            ));
                        }
                    }
                }
            }
            if !res.is_undef() {
                result.push(res);
            }
        }
        if last_step
            && result.len() == 1
            && matches!(&result[0], JV::Arr(_))
            && !result[0].is_sequence()
        {
            return Ok(result.pop().unwrap_or(JV::Undef));
        }
        let mut out = Vec::new();
        for res in result {
            match &res {
                JV::Arr(a) if !(a.jlist && a.flag(F_CONS)) => out.extend(a.items.iter().cloned()),
                _ => out.push(res),
            }
        }
        Ok(JV::seq(out))
    }

    fn evaluate_stages(&self, stages: &[Stage], input: JV, env: &Rc<Frame>) -> JResult<JV> {
        let mut result = input;
        for stage in stages {
            match stage {
                Stage::Filter { expr } => result = self.evaluate_filter(expr, &result, env)?,
                Stage::Index { name } => {
                    for (ee, tuple) in py_iter(&result)?.iter().enumerate() {
                        match tuple {
                            JV::Obj(o) => {
                                o.map
                                    .borrow_mut()
                                    .insert(Arc::from(name.as_str()), JV::Int(ee as i64));
                            }
                            other => {
                                return Err(JErr::type_error(format!(
                                    "'{}' object does not support item assignment",
                                    other.py_type_name()
                                )));
                            }
                        }
                    }
                }
            }
        }
        Ok(result)
    }

    fn evaluate_tuple_step(
        &self,
        step: &Arc<Node>,
        input: &JV,
        tuple_bindings: &JV,
        env: &Rc<Frame>,
    ) -> JResult<JV> {
        if let Kind::Sort(terms) = &step.kind {
            let mut result = if tuple_bindings.is_undef() {
                let sorted = self.evaluate_sort_expression(step, terms, input, env)?;
                let mut out = Vec::new();
                for (ss, item) in py_iter(&sorted)?.into_iter().enumerate() {
                    let mut m = new_obj_map();
                    m.insert(Arc::from("@"), item);
                    if let Some(idx) = &step.index {
                        m.insert(Arc::from(idx.as_str()), JV::Int(ss as i64));
                    }
                    out.push(JV::obj(m));
                }
                JV::jlist_flags(out, F_SEQUENCE | F_TUPLE)
            } else {
                self.evaluate_sort_expression(step, terms, tuple_bindings, env)?
            };
            if let Some(stages) = &step.stages {
                result = self.evaluate_stages(stages, result, env)?;
            }
            return Ok(result);
        }
        let bindings: Vec<JV> = if tuple_bindings.is_undef() {
            py_iter(input)?
                .into_iter()
                .map(|item| {
                    let mut m = new_obj_map();
                    m.insert(Arc::from("@"), item);
                    JV::obj(m)
                })
                .collect()
        } else {
            py_iter(tuple_bindings)?
        };
        let mut result = Vec::new();
        for tb in &bindings {
            let step_env = self.frame_from_tuple(env, tb);
            let at = dict_get(tb, "@")?;
            let res = self.eval(step, &at, &step_env)?;
            if res.is_undef() {
                continue;
            }
            let (items, res_is_tuple) = match &res {
                JV::Arr(a) => (a.items.clone(), a.flag(F_TUPLE)),
                _ => (vec![res.clone()], false),
            };
            for (bb, item) in items.into_iter().enumerate() {
                let mut tuple = match tb {
                    JV::Obj(o) => o.map.borrow().clone(),
                    _ => new_obj_map(),
                };
                if res_is_tuple {
                    match &item {
                        JV::Obj(o) => {
                            for (k, v) in o.map.borrow().iter() {
                                tuple.insert(k.clone(), v.clone());
                            }
                        }
                        other => return Err(dict_update_error(other)),
                    }
                } else {
                    if let Some(focus) = &step.focus {
                        tuple.insert(Arc::from(focus.as_str()), item);
                        tuple.insert(Arc::from("@"), at.clone());
                    } else {
                        tuple.insert(Arc::from("@"), item);
                    }
                    if let Some(idx) = &step.index {
                        tuple.insert(Arc::from(idx.as_str()), JV::Int(bb as i64));
                    }
                    if let Some(label) = &step.ancestor {
                        tuple.insert(Arc::from(label.as_str()), at.clone());
                    }
                }
                result.push(JV::obj(tuple));
            }
        }
        let mut result = JV::jlist_flags(result, F_SEQUENCE | F_TUPLE);
        if let Some(stages) = &step.stages {
            result = self.evaluate_stages(stages, result, env)?;
        }
        Ok(result)
    }

    pub fn evaluate_filter(
        &self,
        predicate: &Arc<Node>,
        input: &JV,
        env: &Rc<Frame>,
    ) -> JResult<JV> {
        let tuple = input.is_tuple_stream();
        let items: Vec<JV> = match input {
            JV::Undef => Vec::new(),
            JV::Arr(a) => a.items.clone(),
            other => vec![other.clone()],
        };
        let flags = if tuple {
            F_SEQUENCE | F_TUPLE
        } else {
            F_SEQUENCE
        };
        let mut results = Vec::new();
        if let Kind::Num(n) = &predicate.kind {
            let len = items.len() as i64;
            let index = match n.to_jv() {
                JV::Int(i) => Some(i),
                JV::Float(f) => Some(f.trunc() as i64),
                _ => None,
            };
            if let Some(mut index) = index {
                if index < 0 {
                    index += len;
                }
                if index >= 0 && index < len {
                    let mut item = items[index as usize].clone();
                    if item.is_undef() {
                        item = JV::Null;
                    }
                    if let JV::Arr(_) = item {
                        return Ok(item);
                    }
                    results.push(item);
                }
            }
            return Ok(JV::jlist_flags(results, flags));
        }
        let len = items.len() as i64;
        for (index, item) in items.iter().enumerate() {
            let (context, env2) = if tuple {
                (dict_get(item, "@")?, self.frame_from_tuple(env, item))
            } else {
                (item.clone(), env.clone())
            };
            let mut res = self.eval(predicate, &context, &env2)?;
            if is_numeric(&res)? {
                res = JV::seq(vec![res]);
            }
            if is_array_of_numbers(&res)? {
                for ires in res.items() {
                    let mut ii = match number::py_int_of_float(to_f64(ires)?)? {
                        JV::Int(i) => i,
                        _ => i64::MAX,
                    };
                    if let JV::Int(i) = ires {
                        ii = *i;
                    }
                    if ii < 0 {
                        ii += len;
                    }
                    if ii == index as i64 {
                        results.push(item.clone());
                    }
                }
            } else if boolize(&res) {
                results.push(item.clone());
            }
        }
        Ok(JV::jlist_flags(results, flags))
    }

    // ----- operators -----

    fn evaluate_binary(
        &self,
        expr: &Arc<Node>,
        op: BinOp,
        lhs_node: &Arc<Node>,
        rhs_node: &Arc<Node>,
        input: &JV,
        env: &Rc<Frame>,
    ) -> JResult<JV> {
        let lhs = self.eval(lhs_node, input, env)?;
        if op == BinOp::And || op == BinOp::Or {
            let l = boolize(&lhs);
            let r = if op == BinOp::And {
                if !l {
                    return Ok(JV::Bool(false));
                }
                self.eval(rhs_node, input, env)
            } else {
                if l {
                    return Ok(JV::Bool(true));
                }
                self.eval(rhs_node, input, env)
            };
            return match r {
                Ok(v) => Ok(JV::Bool(boolize(&v))),
                Err(e) if e.python && e.code != STACK_EXHAUSTED => {
                    Err(JErr::code("Unexpected", expr.position))
                }
                Err(e) => Err(e),
            };
        }
        let rhs = self.eval(rhs_node, input, env)?;
        match op {
            BinOp::Add | BinOp::Sub | BinOp::Mul | BinOp::Div | BinOp::Mod => {
                numeric_op(&lhs, &rhs, op)
            }
            BinOp::Eq | BinOp::Ne => {
                if lhs.is_undef() || rhs.is_undef() {
                    return Ok(JV::Bool(false));
                }
                let l = if lhs.is_number() {
                    JV::Float(to_f64(&lhs)?)
                } else {
                    lhs
                };
                let r = if rhs.is_number() {
                    JV::Float(to_f64(&rhs)?)
                } else {
                    rhs
                };
                let eq = deep_equal(&l, &r);
                Ok(JV::Bool(if op == BinOp::Eq { eq } else { !eq }))
            }
            BinOp::Lt | BinOp::Le | BinOp::Gt | BinOp::Ge => comparison(&lhs, &rhs, op),
            BinOp::Concat => {
                let l = if lhs.is_undef() {
                    String::new()
                } else {
                    crate::stringify::string_of(&lhs, false)?.unwrap_or_default()
                };
                let r = if rhs.is_undef() {
                    String::new()
                } else {
                    crate::stringify::string_of(&rhs, false)?.unwrap_or_default()
                };
                Ok(JV::string(l + &r))
            }
            BinOp::Range => range(&lhs, &rhs),
            BinOp::In => {
                if lhs.is_undef() || rhs.is_undef() {
                    return Ok(JV::Bool(false));
                }
                let found = match &rhs {
                    JV::Arr(a) => a.items.iter().any(|item| py_eq(item, &lhs)),
                    other => py_eq(other, &lhs),
                };
                Ok(JV::Bool(found))
            }
            BinOp::And | BinOp::Or => Ok(JV::Undef),
        }
    }

    fn evaluate_array(
        &self,
        expr: &Arc<Node>,
        items: &[Arc<Node>],
        input: &JV,
        env: &Rc<Frame>,
    ) -> JResult<JV> {
        let mut out: Vec<JV> = Vec::new();
        for (idx, item) in items.iter().enumerate() {
            env.is_parallel_call.set(idx > 0);
            let value = self.eval(item, input, env)?;
            if value.is_undef() {
                continue;
            }
            if item.value.as_deref() == Some("[") {
                out.push(value);
            } else {
                match &value {
                    JV::Arr(a) => out.extend(a.items.iter().cloned()),
                    _ => out.push(value),
                }
            }
        }
        let flags = if expr.consarray { F_CONS } else { 0 };
        Ok(JV::jlist_flags(out, flags))
    }

    fn evaluate_wildcard(&self, input: &JV) -> JV {
        let mut input = input.clone();
        if let JV::Arr(a) = &input {
            if a.flag(F_OUTER) && !a.is_empty() {
                input = a.items[0].clone();
            }
        }
        let values: Vec<JV> = match &input {
            JV::Obj(o) => o.map.borrow().values().cloned().collect(),
            JV::Arr(a) => a.items.clone(),
            _ => Vec::new(),
        };
        let mut out = Vec::new();
        let mut is_seq = true;
        for value in values {
            if let JV::Arr(_) = value {
                let mut flat = Vec::new();
                flatten(&value, &mut flat);
                // `Functions.append` returns a new flag-less JList.
                if !flat.is_empty() || !out.is_empty() || is_seq {
                    is_seq = false;
                }
                out.extend(flat);
            } else {
                out.push(value);
            }
        }
        if is_seq { JV::seq(out) } else { JV::jlist(out) }
    }

    // ----- objects -----

    fn evaluate_group(
        &self,
        pairs: &[(Arc<Node>, Arc<Node>)],
        position: i64,
        input: &JV,
        env: &Rc<Frame>,
    ) -> JResult<JV> {
        self.group_impl(pairs, position, input, env)
    }

    fn evaluate_group_expression(&self, g: &Group, input: &JV, env: &Rc<Frame>) -> JResult<JV> {
        self.group_impl(&g.pairs, g.position, input, env)
    }

    fn group_impl(
        &self,
        pairs: &[(Arc<Node>, Arc<Node>)],
        position: i64,
        input: &JV,
        env: &Rc<Frame>,
    ) -> JResult<JV> {
        let reduce = input.is_tuple_stream();
        let mut items: Vec<JV> = match input {
            JV::Arr(a) => a.items.clone(),
            other => vec![other.clone()],
        };
        if items.is_empty() {
            items.push(JV::Undef);
        }
        // key -> (data, expr index)
        let mut groups: indexmap::IndexMap<Arc<str>, (JV, usize)> = indexmap::IndexMap::new();
        for item in &items {
            let env2 = if reduce {
                self.frame_from_tuple(env, item)
            } else {
                env.clone()
            };
            for (pair_index, (kexpr, _)) in pairs.iter().enumerate() {
                let ctx = if reduce {
                    dict_get(item, "@")?
                } else {
                    item.clone()
                };
                let key = self.eval(kexpr, &ctx, &env2)?;
                match &key {
                    JV::Undef => {}
                    JV::Str(k) => {
                        if let Some(entry) = groups.get_mut(k) {
                            if entry.1 != pair_index {
                                return Err(JErr::with1("D1009", position, k.to_string()));
                            }
                            entry.0 = append(&entry.0, item);
                        } else {
                            groups.insert(k.clone(), (item.clone(), pair_index));
                        }
                    }
                    other => return Err(JErr::new("T1003", position, other.arg(), None, None)),
                }
            }
        }
        let mut result = new_obj_map();
        for (idx, (k, (data, expr_index))) in groups.into_iter().enumerate() {
            let mut context = data.clone();
            let mut env2 = env.clone();
            if reduce {
                let tuple = self.reduce_tuple_stream(&data)?;
                context = dict_get(&tuple, "@")?;
                if let JV::Obj(o) = &tuple {
                    o.map.borrow_mut().shift_remove("@");
                }
                env2 = self.frame_from_tuple(env, &tuple);
            }
            env2.is_parallel_call.set(idx > 0);
            let res = self.eval(&pairs[expr_index].1, &context, &env2)?;
            if !res.is_undef() {
                result.insert(k, res);
            }
        }
        Ok(JV::obj(result))
    }

    fn reduce_tuple_stream(&self, stream: &JV) -> JResult<JV> {
        let JV::Arr(a) = stream else {
            return Ok(stream.clone());
        };
        let first = a.items.first().ok_or_else(index_out_of_range)?;
        let mut result = match first {
            JV::Obj(o) => o.map.borrow().clone(),
            other => {
                return Err(JErr::type_error(format!(
                    "'{}' object is not iterable",
                    other.py_type_name()
                )));
            }
        };
        for el in &a.items[1..] {
            if let JV::Obj(o) = el {
                for (k, v) in o.map.borrow().iter() {
                    let cur = result
                        .get(k)
                        .cloned()
                        .ok_or_else(|| JErr::py("KeyError", drc_core::pystr::repr(k)))?;
                    result.insert(k.clone(), append(&cur, v));
                }
            }
        }
        Ok(JV::obj(result))
    }

    // ----- sorting -----

    fn evaluate_sort_expression(
        &self,
        expr: &Arc<Node>,
        terms: &[SortTerm],
        input: &JV,
        env: &Rc<Frame>,
    ) -> JResult<JV> {
        let is_tuple_sort = input.is_tuple_stream();
        let mut cmp = |a: &JV, b: &JV| -> JResult<i64> {
            self.count_apply();
            let mut comp = 0i64;
            for term in terms {
                if comp != 0 {
                    break;
                }
                let eval_term = |x: &JV| -> JResult<JV> {
                    if is_tuple_sort {
                        let env2 = self.frame_from_tuple(env, x);
                        self.eval(&term.expression, &dict_get(x, "@")?, &env2)
                    } else {
                        self.eval(&term.expression, x, env)
                    }
                };
                let aa = eval_term(a)?;
                let bb = eval_term(b)?;
                if aa.is_undef() {
                    comp = if bb.is_undef() { 0 } else { 1 };
                    continue;
                }
                if bb.is_undef() {
                    comp = -1;
                    continue;
                }
                let ok = |v: &JV| v.is_number() || matches!(v, JV::Str(_));
                if !ok(&aa) || !ok(&bb) {
                    return Err(JErr::new("T2008", expr.position, aa.arg(), bb.arg(), None));
                }
                let same = (aa.is_number() && bb.is_number())
                    || (matches!(aa, JV::Str(_)) && matches!(bb, JV::Str(_)));
                if !same {
                    return Err(JErr::new("T2007", expr.position, aa.arg(), bb.arg(), None));
                }
                let ord = match (&aa, &bb) {
                    (JV::Str(x), JV::Str(y)) => x.cmp(y),
                    _ => num_cmp(&aa, &bb).unwrap_or(std::cmp::Ordering::Greater),
                };
                comp = match ord {
                    std::cmp::Ordering::Equal => 0,
                    std::cmp::Ordering::Less => -1,
                    std::cmp::Ordering::Greater => 1,
                };
                if term.descending {
                    comp = -comp;
                }
            }
            Ok(comp)
        };
        functions::array::sort_with(input, &mut cmp)
    }

    // ----- functions -----

    fn evaluate_function(
        &self,
        expr: &Arc<Node>,
        input: &JV,
        env: &Rc<Frame>,
        applyto: Option<JV>,
    ) -> JResult<JV> {
        let (Kind::Function { procedure, args } | Kind::Partial { procedure, args }) = &expr.kind
        else {
            return Ok(JV::Undef);
        };
        let proc_ = self.eval(procedure, input, env)?;
        let first_step_value = match &procedure.kind {
            Kind::Path(steps) => Some(steps[0].value.clone().unwrap_or_else(|| "None".into())),
            _ => None,
        };
        if proc_.is_undef() {
            if let Some(name) = &first_step_value {
                if !self.lookup(env, name).is_undef() {
                    return Err(JErr::with1("T1005", expr.position, name.clone()));
                }
            }
        }
        let mut evaluated = Vec::new();
        if let Some(ctx) = applyto {
            evaluated.push(ctx);
        }
        for a in args {
            evaluated.push(self.eval(a, input, env)?);
        }
        if proc_.is_undef() {
            return Err(JErr::code("T1006", expr.position));
        }
        match self.apply(&proc_, evaluated, input, env) {
            Ok(v) => Ok(v),
            Err(mut e) => {
                if e.python {
                    return Err(e);
                }
                if e.location < 0 {
                    e.location = expr.position;
                }
                if e.is_signature_error() && e.expected.is_none() {
                    let call_name = match &procedure.kind {
                        Kind::Variable(v) => Some(v.clone()),
                        Kind::Path(_) => first_step_value,
                        _ => None,
                    };
                    if let Some(name) = call_name {
                        return Err(e.named(&name));
                    }
                }
                Err(e)
            }
        }
    }

    #[allow(clippy::while_let_loop)]
    pub fn apply(&self, proc_: &JV, args: Vec<JV>, input: &JV, env: &Rc<Frame>) -> JResult<JV> {
        self.count_apply();
        let mut result = self.apply_inner(proc_, args, input, env)?;
        loop {
            let JV::Func(f) = &result else { break };
            let Func::Lambda(l) = &**f else { break };
            if !l.thunk {
                break;
            }
            let LambdaBody::Ast(body) = &l.body else {
                break;
            };
            let Kind::Function {
                procedure,
                args: targs,
            } = &body.kind
            else {
                break;
            };
            let next = self.eval(procedure, &l.input, &l.env)?;
            let mut evaluated = Vec::new();
            for a in targs {
                evaluated.push(self.eval(a, &l.input, &l.env)?);
            }
            result = self.apply_inner(&next, evaluated, input, env)?;
        }
        Ok(result)
    }

    fn apply_inner(&self, proc_: &JV, args: Vec<JV>, input: &JV, _env: &Rc<Frame>) -> JResult<JV> {
        let JV::Func(f) = proc_ else {
            return Err(JErr::code("T1006", 0));
        };
        match &**f {
            Func::Lambda(l) => {
                let validated = match &l.signature {
                    Some(sig) => sig.validate(&args, input)?,
                    None => args,
                };
                self.apply_procedure(l, validated)
            }
            Func::Native(b) => {
                let validated = b.signature().validate(&args, input)?;
                self.call_native(b, validated)
            }
            Func::Transform { node, env } => {
                let validated = transform_signature().validate(&args, input)?;
                self.call_transformer(node, env, &validated)
            }
            Func::Next(state) => self.call_next(state, &args),
            Func::Regex(re) => {
                let mut res = Vec::new();
                for s in &args {
                    if let JV::Str(text) = s {
                        let matches = re.find_iter(text)?;
                        let state = RegexIter {
                            text: text.clone(),
                            matches,
                            index: 0,
                        };
                        res.push(regex_closure(state));
                    }
                }
                if res.len() == 1 {
                    Ok(res.pop().unwrap_or(JV::Undef))
                } else {
                    Ok(JV::list(res))
                }
            }
        }
    }

    fn call_next(&self, state: &RefCell<RegexIter>, args: &[JV]) -> JResult<JV> {
        if !args.is_empty() {
            let n = args.len();
            return Err(JErr::type_error(format!(
                "Jsonata._regex_closure.<locals>.<lambda>() takes 0 positional arguments but {n} {} given",
                if n == 1 { "was" } else { "were" }
            )));
        }
        let st = state.borrow();
        let next = RegexIter {
            text: st.text.clone(),
            matches: st.matches.clone(),
            index: st.index,
        };
        drop(st);
        Ok(regex_closure(next))
    }

    pub fn call_native(&self, b: &'static Builtin, args: Vec<JV>) -> JResult<JV> {
        let mut call_args = args;
        if !b.varargs {
            if call_args.len() > b.nargs {
                let n = b.nargs;
                return Err(JErr::type_error(format!(
                    "Functions.{}() takes {} positional argument{} but {} {} given",
                    b.py_name,
                    n,
                    if n == 1 { "" } else { "s" },
                    call_args.len(),
                    if call_args.len() == 1 { "was" } else { "were" }
                )));
            }
            while call_args.len() < b.nargs {
                call_args.push(JV::Undef);
            }
        } else if call_args.is_empty() {
            call_args.push(JV::Undef);
        }
        let res = (b.imp)(self, &call_args)?;
        if is_numeric(&res)? {
            number::convert_number(&res)
        } else {
            Ok(res)
        }
    }

    fn apply_procedure(&self, l: &Lambda, args: Vec<JV>) -> JResult<JV> {
        let env = self.create_frame(Some(l.env.clone()));
        for (i, name) in l.params.iter().enumerate() {
            if i >= args.len() {
                break;
            }
            env.bind(name, args[i].clone());
        }
        match &l.body {
            LambdaBody::Ast(body) => self.eval(body, &l.input, &env),
            LambdaBody::Native(native) => self.apply_native_function(l, native, &env),
        }
    }

    fn apply_native_function(&self, l: &Lambda, native: &Rc<Func>, env: &Rc<Frame>) -> JResult<JV> {
        let names = l.native_args.clone().unwrap_or_default();
        let args: Vec<JV> = names.iter().map(|n| self.lookup(env, n)).collect();
        let before = self.applies.get();
        let (result, sig, name): (
            JResult<JV>,
            Option<Arc<crate::signature::Signature>>,
            Option<String>,
        ) = match &**native {
            Func::Native(b) => (
                self.call_native(b, args.clone()),
                Some(b.signature_arc()),
                Some(b.name.to_string()),
            ),
            Func::Transform { node, env: tenv } => (
                self.call_transformer(node, tenv, &args),
                Some(transform_signature_arc()),
                None,
            ),
            Func::Next(state) => (self.call_next(state, &args), None, None),
            _ => (Ok(JV::Undef), None, None),
        };
        let is_native = matches!(&**native, Func::Native(_));
        let name_err = |e: JErr| -> JErr {
            match &name {
                Some(n) if e.is_signature_error() && e.expected.is_none() => e.named(n),
                _ => e,
            }
        };
        match result {
            Ok(v) => Ok(v),
            Err(e) if e.code == STACK_EXHAUSTED => Err(e),
            Err(e) if !e.python => {
                if self.applies.get() != before {
                    return Err(name_err(e));
                }
                if let Some(sig) = &sig {
                    let mut supplied = args.clone();
                    while supplied.last().is_some_and(JV::is_undef) {
                        supplied.pop();
                    }
                    if let Err(v) = sig.validate(&supplied, &l.input) {
                        return Err(name_err(v));
                    }
                }
                Err(name_err(e))
            }
            Err(e) => {
                let retag = matches!(
                    e.code.as_str(),
                    "TypeError" | "ValueError" | "AttributeError"
                );
                if !retag || !is_native || self.applies.get() != before {
                    return Err(e);
                }
                if let Some(sig) = &sig {
                    let mut supplied = args.clone();
                    while supplied.last().is_some_and(JV::is_undef) {
                        supplied.pop();
                    }
                    if let Err(v) = sig.validate(&supplied, &l.input) {
                        return Err(name_err(v));
                    }
                }
                Err(JErr::new("T0410", -1, None, name, None))
            }
        }
    }

    fn evaluate_partial(
        &self,
        expr: &Arc<Node>,
        procedure: &Arc<Node>,
        args: &[Arc<Node>],
        input: &JV,
        env: &Rc<Frame>,
    ) -> JResult<JV> {
        let mut evaluated: Vec<Option<JV>> = Vec::new();
        for a in args {
            if matches!(a.kind, Kind::Placeholder) {
                evaluated.push(None);
            } else {
                evaluated.push(Some(self.eval(a, input, env)?));
            }
        }
        let proc_ = self.eval(procedure, input, env)?;
        let first_step_value = match &procedure.kind {
            Kind::Path(steps) => Some(steps[0].value.clone().unwrap_or_else(|| "None".into())),
            _ => None,
        };
        if proc_.is_undef() {
            if let Some(name) = &first_step_value {
                if !self.lookup(env, name).is_undef() {
                    return Err(JErr::with1("T1007", expr.position, name.clone()));
                }
            }
        }
        if let JV::Func(f) = &proc_ {
            match &**f {
                Func::Lambda(l) => return Ok(self.partial_apply_procedure(l, &evaluated, None)),
                Func::Native(_) | Func::Transform { .. } | Func::Next(_) => {
                    return self.partial_apply_native(f, &evaluated);
                }
                Func::Regex(_) => {}
            }
        }
        let name = first_step_value.or_else(|| procedure.value.clone());
        Err(JErr::new("T1008", expr.position, name, None, None))
    }

    fn partial_apply_procedure(
        &self,
        l: &Lambda,
        args: &[Option<JV>],
        env_override: Option<Rc<Frame>>,
    ) -> JV {
        let env = self.create_frame(Some(env_override.unwrap_or_else(|| l.env.clone())));
        let mut unbound = Vec::new();
        for (index, param) in l.params.iter().enumerate() {
            match args.get(index) {
                Some(None) => unbound.push(param.clone()),
                Some(Some(v)) => env.bind(param, v.clone()),
                None => env.bind(param, JV::Undef),
            }
        }
        let body = match &l.body {
            LambdaBody::Ast(n) => LambdaBody::Ast(n.clone()),
            LambdaBody::Native(f) => LambdaBody::Native(f.clone()),
        };
        JV::func(Func::Lambda(Lambda {
            params: unbound,
            signature: None,
            body,
            input: l.input.clone(),
            env,
            thunk: false,
            native_args: l.native_args.clone(),
        }))
    }

    fn partial_apply_native(&self, native: &Rc<Func>, args: &[Option<JV>]) -> JResult<JV> {
        let nargs = match &**native {
            Func::Native(b) => {
                if b.varargs {
                    1
                } else {
                    b.nargs
                }
            }
            Func::Transform { .. } => 1,
            _ => 0,
        };
        let names: Vec<String> = (0..nargs).map(|i| format!("p{i}")).collect();
        // `self.parser.parse("function($p0, ...){ _ }")` is evaluated lazily: only its
        // parameter list matters, the body is replaced by the native function.
        let _ = partial_template(nargs);
        let template = Lambda {
            params: names.clone(),
            signature: None,
            body: LambdaBody::Native(native.clone()),
            input: JV::Undef,
            env: self.cur_env.borrow().clone(),
            thunk: false,
            native_args: Some(names),
        };
        let cur = self.cur_env.borrow().clone();
        Ok(self.partial_apply_procedure(&template, args, Some(cur)))
    }

    fn evaluate_apply(
        &self,
        expr: &Arc<Node>,
        lhs_node: &Arc<Node>,
        rhs_node: &Arc<Node>,
        input: &JV,
        env: &Rc<Frame>,
    ) -> JResult<JV> {
        let lhs = self.eval(lhs_node, input, env)?;
        if matches!(rhs_node.kind, Kind::Function { .. }) {
            return self.evaluate_function(rhs_node, input, env, Some(lhs));
        }
        let func = self.eval(rhs_node, input, env)?;
        if !func.is_function_like() && !lhs.is_function_like() {
            return Err(JErr::new("T2006", expr.position, func.arg(), None, None));
        }
        if lhs.is_function_like() {
            let chain = self.eval(&CHAIN_AST, &JV::Undef, env)?;
            self.apply(&chain, vec![lhs, func], &JV::Undef, env)
        } else {
            self.apply(&func, vec![lhs], &JV::Undef, env)
        }
    }

    fn call_transformer(&self, node: &Arc<Node>, env: &Rc<Frame>, args: &[JV]) -> JResult<JV> {
        let Kind::Transform {
            pattern,
            update,
            delete,
        } = &node.kind
        else {
            return Ok(JV::Undef);
        };
        let obj = args.first().cloned().unwrap_or(JV::Undef);
        if obj.is_undef() {
            return Ok(JV::Undef);
        }
        let result = functions::object::function_clone(&obj)?;
        let matches = self.eval(pattern, &result, env)?;
        if !matches.is_undef() {
            let list = match &matches {
                JV::Arr(a) => a.items.clone(),
                other => vec![other.clone()],
            };
            for m in &list {
                let upd = self.eval(update, m, env)?;
                if !upd.is_undef() {
                    let JV::Obj(u) = &upd else {
                        return Err(JErr::new("T2011", update.position, upd.arg(), None, None));
                    };
                    let entries: Vec<(Arc<str>, JV)> = u
                        .map
                        .borrow()
                        .iter()
                        .map(|(k, v)| (k.clone(), v.clone()))
                        .collect();
                    for (k, v) in entries {
                        match m {
                            JV::Obj(o) => {
                                o.map.borrow_mut().insert(k, v);
                            }
                            JV::Arr(_) => {
                                return Err(JErr::type_error(
                                    "list indices must be integers or slices, not str",
                                ));
                            }
                            other => {
                                return Err(JErr::type_error(format!(
                                    "'{}' object does not support item assignment",
                                    other.py_type_name()
                                )));
                            }
                        }
                    }
                }
                if let Some(del) = delete {
                    let deletions = self.eval(del, m, env)?;
                    if !deletions.is_undef() {
                        let items = match &deletions {
                            JV::Arr(a) => a.items.clone(),
                            other => vec![other.clone()],
                        };
                        if !items.iter().all(|i| matches!(i, JV::Str(_))) {
                            return Err(JErr::new(
                                "T2012",
                                del.position,
                                deletions.arg(),
                                None,
                                None,
                            ));
                        }
                        if let JV::Obj(o) = m {
                            for item in &items {
                                if let JV::Str(k) = item {
                                    o.map.borrow_mut().shift_remove(&**k);
                                }
                            }
                        }
                    }
                }
            }
        }
        Ok(result)
    }

    /// `Functions.func_apply` used by higher-order functions.
    pub fn func_apply(&self, func: &JV, args: Vec<JV>) -> JResult<JV> {
        if func.is_lambda() {
            let env = self.cur_env.borrow().clone();
            return self.apply(func, args, &JV::Undef, &env);
        }
        match func {
            JV::Func(f) => match &**f {
                Func::Native(b) => {
                    self.count_apply();
                    self.call_native(b, args)
                }
                Func::Transform { node, env } => {
                    self.count_apply();
                    self.call_transformer(node, env, &args)
                }
                Func::Next(state) => {
                    self.count_apply();
                    self.call_next(state, &args)
                }
                Func::Regex(_) => Err(JErr::py(
                    "AttributeError",
                    "'re.Pattern' object has no attribute 'call'",
                )),
                Func::Lambda(_) => Ok(JV::Undef),
            },
            other => Err(JErr::py(
                "AttributeError",
                format!("'{}' object has no attribute 'call'", other.py_type_name()),
            )),
        }
    }

    /// `Functions.get_function_arity`.
    pub fn function_arity(&self, func: &JV) -> JResult<usize> {
        match func {
            JV::Func(f) => match &**f {
                Func::Native(b) => Ok(b.signature().min_number_of_args()),
                Func::Transform { .. } => Ok(1),
                Func::Next(_) => Ok(0),
                Func::Lambda(l) => Ok(l.params.len()),
                Func::Regex(_) => Err(JErr::py(
                    "AttributeError",
                    "'re.Pattern' object has no attribute 'arguments'",
                )),
            },
            other => Err(JErr::py(
                "AttributeError",
                format!(
                    "'{}' object has no attribute 'arguments'",
                    other.py_type_name()
                ),
            )),
        }
    }

    /// `Functions.hof_func_args`.
    pub fn hof_args(&self, func: &JV, a1: JV, a2: JV, a3: JV) -> JResult<Vec<JV>> {
        let len = self.function_arity(func)?;
        let mut out = vec![a1];
        if len >= 2 {
            out.push(a2);
        }
        if len >= 3 {
            out.push(a3);
        }
        Ok(out)
    }

    /// Parse and evaluate an expression for `$eval`.
    pub fn eval_source(&self, source: &str, input: &JV, env: &Rc<Frame>) -> JResult<JV> {
        let ast = crate::parser::parse(source).map_err(|_| JErr::code("D3120", -1))?;
        match self.eval(&ast, input, env) {
            Ok(v) => Ok(v),
            Err(e) if e.code == STACK_EXHAUSTED => Err(e),
            Err(_) => Err(JErr::code("D3121", -1)),
        }
    }
}

fn partial_template(nargs: usize) -> Arc<Node> {
    let mut cache = NATIVE_PARTIAL_CACHE
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    cache
        .entry(nargs)
        .or_insert_with(|| {
            let params: Vec<String> = (0..nargs).map(|i| format!("$p{i}")).collect();
            crate::parser::parse(&format!("function({}){{ _ }}", params.join(", ")))
                .expect("template parses")
        })
        .clone()
}

static TRANSFORM_SIG: LazyLock<Arc<crate::signature::Signature>> = LazyLock::new(|| {
    Arc::new(crate::signature::Signature::parse("<(oa):o>", None).expect("signature parses"))
});

fn transform_signature() -> &'static crate::signature::Signature {
    &TRANSFORM_SIG
}

fn transform_signature_arc() -> Arc<crate::signature::Signature> {
    TRANSFORM_SIG.clone()
}

fn regex_closure(mut state: RegexIter) -> JV {
    if state.index >= state.matches.len() {
        return JV::Undef;
    }
    let spans = state.matches[state.index].clone();
    state.index += 1;
    let (s, e) = spans[0].unwrap_or((0, 0));
    let text = state.text.clone();
    let matched = JV::str(&text[s..e]);
    let mut m = new_obj_map();
    m.insert(Arc::from("match"), matched.clone());
    m.insert(Arc::from("start"), JV::Int(char_index(&text, s) as i64));
    m.insert(Arc::from("end"), JV::Int(char_index(&text, e) as i64));
    m.insert(Arc::from("groups"), JV::list(vec![matched]));
    m.insert(Arc::from("next"), JV::func(Func::Next(RefCell::new(state))));
    JV::obj(m)
}

// ----- helpers shared with the function library -----

pub(crate) fn index_out_of_range() -> JErr {
    JErr::py("IndexError", "list index out of range")
}

fn dict_update_error(v: &JV) -> JErr {
    JErr::type_error(format!("'{}' object is not iterable", v.py_type_name()))
}

/// `tuple["@"]`-style dict access.
pub(crate) fn dict_get(v: &JV, key: &str) -> JResult<JV> {
    match v {
        JV::Obj(o) => o
            .map
            .borrow()
            .get(key)
            .cloned()
            .ok_or_else(|| JErr::py("KeyError", drc_core::pystr::repr(key))),
        JV::Arr(_) => Err(JErr::type_error(
            "list indices must be integers or slices, not str",
        )),
        JV::Str(_) => Err(JErr::type_error(
            "string indices must be integers, not 'str'",
        )),
        other => Err(JErr::type_error(format!(
            "'{}' object is not subscriptable",
            other.py_type_name()
        ))),
    }
}

/// Python iteration over a value.
pub(crate) fn py_iter(v: &JV) -> JResult<Vec<JV>> {
    match v {
        JV::Arr(a) => Ok(a.items.clone()),
        JV::Obj(o) => Ok(o.map.borrow().keys().map(|k| JV::Str(k.clone())).collect()),
        JV::Str(s) => Ok(s.chars().map(|c| JV::string(c.to_string())).collect()),
        other => Err(JErr::type_error(format!(
            "'{}' object is not iterable",
            other.py_type_name()
        ))),
    }
}

/// `Functions.lookup`.
pub(crate) fn lookup_field(input: &JV, key: &str) -> JV {
    match input {
        JV::Arr(a) => {
            let mut out = Vec::new();
            for inp in &a.items {
                let res = lookup_field(inp, key);
                match res {
                    JV::Undef => {}
                    JV::Arr(r) => out.extend(r.items.iter().cloned()),
                    other => out.push(other),
                }
            }
            JV::seq(out)
        }
        JV::Obj(o) => match o.map.borrow().get(key) {
            None => JV::Undef,
            Some(JV::Undef) => JV::Null,
            Some(v) => v.clone(),
        },
        _ => JV::Undef,
    }
}

/// `Functions.append`.
pub(crate) fn append(a: &JV, b: &JV) -> JV {
    if a.is_undef() {
        return b.clone();
    }
    if b.is_undef() {
        return a.clone();
    }
    let mut out: Vec<JV> = match a {
        JV::Arr(x) => x.items.clone(),
        other => vec![other.clone()],
    };
    match b {
        JV::Arr(y) => out.extend(y.items.iter().cloned()),
        other => out.push(other.clone()),
    }
    JV::jlist(out)
}

fn flatten(v: &JV, out: &mut Vec<JV>) {
    match v {
        JV::Arr(a) => {
            for item in &a.items {
                flatten(item, out);
            }
        }
        other => out.push(other.clone()),
    }
}

fn evaluate_descendants(input: &JV) -> JV {
    if input.is_undef() {
        return JV::Undef;
    }
    let mut out = Vec::new();
    let mut stack = vec![input.clone()];
    while let Some(v) = stack.pop() {
        match &v {
            JV::Arr(a) => {
                for m in a.items.iter().rev() {
                    stack.push(m.clone());
                }
            }
            JV::Obj(o) => {
                out.push(v.clone());
                let values: Vec<JV> = o.map.borrow().values().cloned().collect();
                for m in values.into_iter().rev() {
                    stack.push(m);
                }
            }
            _ => out.push(v.clone()),
        }
    }
    if out.len() == 1 {
        out.pop().unwrap_or(JV::Undef)
    } else {
        JV::seq(out)
    }
}

/// `Functions.to_boolean`.
pub(crate) fn to_boolean(v: &JV) -> Option<bool> {
    match v {
        JV::Undef => None,
        JV::Arr(a) => match a.items.len() {
            0 => Some(false),
            1 => to_boolean(&a.items[0]),
            _ => Some(a.items.iter().any(boolize)),
        },
        JV::Str(s) => Some(!s.is_empty()),
        JV::Bool(b) => Some(*b),
        JV::Int(i) => Some(*i != 0),
        JV::Big(_) => Some(true),
        JV::Float(f) => Some(*f != 0.0),
        JV::Obj(o) => Some(!o.map.borrow().is_empty()),
        JV::Null | JV::Func(_) => Some(false),
    }
}

/// `Jsonata.boolize`.
pub(crate) fn boolize(v: &JV) -> bool {
    to_boolean(v).unwrap_or(false)
}

/// `Utils.is_array_of_numbers`.
pub(crate) fn is_array_of_numbers(v: &JV) -> JResult<bool> {
    match v {
        JV::Arr(a) => {
            for o in &a.items {
                if !is_numeric(o)? {
                    return Ok(false);
                }
            }
            Ok(true)
        }
        _ => Ok(false),
    }
}

fn numeric_op(lhs: &JV, rhs: &JV, op: BinOp) -> JResult<JV> {
    if !lhs.is_undef() && !is_numeric(lhs)? {
        return Err(JErr::new(
            "T2001",
            -1,
            Some(op.as_str().to_string()),
            lhs.arg(),
            None,
        ));
    }
    if !rhs.is_undef() && !is_numeric(rhs)? {
        return Err(JErr::new(
            "T2002",
            -1,
            Some(op.as_str().to_string()),
            rhs.arg(),
            None,
        ));
    }
    if lhs.is_undef() || rhs.is_undef() {
        return Ok(JV::Undef);
    }
    let l = to_f64(lhs)?;
    let r = to_f64(rhs)?;
    match op {
        BinOp::Add => convert_float(l + r),
        BinOp::Sub => convert_float(l - r),
        BinOp::Mul => convert_float(l * r),
        BinOp::Div => {
            if r == 0.0 {
                return Err(JErr::py("ZeroDivisionError", "float division by zero"));
            }
            convert_float(l / r)
        }
        _ => {
            let m = number::py_fmod(l, r)?;
            let i = number::py_int_of_float(m)?;
            number::convert_number(&i)
        }
    }
}

fn comparison(lhs: &JV, rhs: &JV, op: BinOp) -> JResult<JV> {
    let comparable = |v: &JV| v.is_undef() || matches!(v, JV::Str(_)) || v.is_number();
    if !comparable(lhs) || !comparable(rhs) {
        let v = if lhs.is_undef() { rhs } else { lhs };
        return Err(JErr::new(
            "T2010",
            0,
            Some(op.as_str().to_string()),
            v.arg(),
            None,
        ));
    }
    if lhs.is_undef() || rhs.is_undef() {
        return Ok(JV::Undef);
    }
    use std::cmp::Ordering;
    let ord: Option<Ordering> = match (lhs, rhs) {
        (JV::Str(a), JV::Str(b)) => Some(a.cmp(b)),
        (JV::Str(_), _) | (_, JV::Str(_)) => {
            return Err(JErr::new(
                "T2009",
                0,
                lhs.arg(),
                rhs.arg(),
                Some(op.as_str().to_string()),
            ));
        }
        (JV::Float(_), JV::Float(_)) | (JV::Int(_) | JV::Big(_), JV::Int(_) | JV::Big(_)) => {
            num_cmp(lhs, rhs)
        }
        _ => {
            let a = to_f64(lhs)?;
            let b = to_f64(rhs)?;
            a.partial_cmp(&b)
        }
    };
    let r = match ord {
        None => false,
        Some(o) => match op {
            BinOp::Lt => o == Ordering::Less,
            BinOp::Le => o != Ordering::Greater,
            BinOp::Gt => o == Ordering::Greater,
            _ => o != Ordering::Less,
        },
    };
    Ok(JV::Bool(r))
}

fn range(lhs: &JV, rhs: &JV) -> JResult<JV> {
    let is_int = |v: &JV| matches!(v, JV::Int(_) | JV::Big(_));
    if !lhs.is_undef() && !is_int(lhs) {
        return Err(JErr::new("T2003", -1, lhs.arg(), None, None));
    }
    if !rhs.is_undef() && !is_int(rhs) {
        return Err(JErr::new("T2004", -1, rhs.arg(), None, None));
    }
    if lhs.is_undef() || rhs.is_undef() {
        return Ok(JV::Undef);
    }
    let l = crate::value::to_big(lhs);
    let r = crate::value::to_big(rhs);
    if l > r {
        return Ok(JV::Undef);
    }
    let size = r.sub(&l).add_small(1);
    if size > crate::bigint::BigInt::from_i64(10_000_000) {
        return Err(JErr::with1("D2014", -1, size.to_string()));
    }
    let (Some(a), Some(b)) = (l.to_i64(), r.to_i64()) else {
        return Ok(JV::Undef);
    };
    Ok(JV::list((a..=b).map(JV::Int).collect()))
}
