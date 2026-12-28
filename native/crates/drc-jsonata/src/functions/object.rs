//! Object functions, `$type`, `$error`, `$assert`, `$eval`, `$clone`.

use std::sync::Arc;

use super::arg;
use crate::error::{JErr, JResult};
use crate::eval::{Ev, append, lookup_field};
use crate::value::{F_OUTER, F_SEQUENCE, Func, JV, new_obj_map};

pub(super) fn keys(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    Ok(JV::seq(keys_of(arg(args, 0))))
}

fn keys_of(v: &JV) -> Vec<JV> {
    match v {
        JV::Arr(a) => {
            let mut seen = indexmap::IndexSet::<Arc<str>>::new();
            for el in &a.items {
                for k in keys_of(el) {
                    if let JV::Str(s) = k {
                        seen.insert(s);
                    }
                }
            }
            seen.into_iter().map(JV::Str).collect()
        }
        JV::Obj(o) => o.map.borrow().keys().map(|k| JV::Str(k.clone())).collect(),
        _ => Vec::new(),
    }
}

pub(super) fn lookup(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (input, key) = (arg(args, 0), arg(args, 1));
    match key {
        JV::Str(k) => Ok(lookup_field(input, k)),
        _ => match input {
            JV::Arr(_) => Ok(JV::seq(Vec::new())),
            _ => Ok(JV::Undef),
        },
    }
}

pub(super) fn exists(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    Ok(JV::Bool(!arg(args, 0).is_undef()))
}

fn spread_of(v: &JV) -> JV {
    match v {
        JV::Arr(a) => {
            let mut result = JV::seq(Vec::new());
            for item in &a.items {
                result = append(&result, &spread_of(item));
            }
            result
        }
        JV::Obj(o) => {
            let out = o
                .map
                .borrow()
                .iter()
                .map(|(k, v)| {
                    let mut m = new_obj_map();
                    m.insert(k.clone(), v.clone());
                    JV::obj(m)
                })
                .collect();
            JV::seq(out)
        }
        other => other.clone(),
    }
}

pub(super) fn spread(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    Ok(spread_of(arg(args, 0)))
}

pub(super) fn merge(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let v = arg(args, 0);
    if v.is_undef() {
        return Ok(JV::Undef);
    }
    let mut result = new_obj_map();
    for obj in crate::eval::py_iter(v)? {
        match &obj {
            JV::Arr(a) => {
                for (i, item) in a.items.iter().enumerate() {
                    result.insert(Arc::from(i.to_string()), item.clone());
                }
            }
            JV::Obj(o) => {
                for (k, item) in o.map.borrow().iter() {
                    result.insert(k.clone(), item.clone());
                }
            }
            _ => {}
        }
    }
    Ok(JV::obj(result))
}

pub(super) fn error(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let msg = match arg(args, 0) {
        JV::Undef => "$error() function evaluated".to_string(),
        other => other.py_str(),
    };
    Err(JErr::with1("D3137", -1, msg))
}

pub(super) fn assert_fn(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (condition, message) = (arg(args, 0), arg(args, 1));
    if matches!(condition, JV::Null) {
        return Err(JErr::code("T0410", -1));
    }
    if !condition.py_truthy() {
        let msg = match message {
            JV::Undef => "$assert() statement failed".to_string(),
            other => other.py_str(),
        };
        return Err(JErr::with1("D3141", -1, msg));
    }
    Ok(JV::Undef)
}

pub(super) fn type_of(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    Ok(match arg(args, 0) {
        JV::Undef => JV::Undef,
        JV::Null => JV::str("null"),
        JV::Bool(_) => JV::str("boolean"),
        JV::Int(_) | JV::Big(_) | JV::Float(_) => JV::str("number"),
        JV::Str(_) => JV::str("string"),
        JV::Arr(_) => JV::str("array"),
        JV::Func(f) if !matches!(**f, Func::Regex(_)) => JV::str("function"),
        _ => JV::str("object"),
    })
}

pub(super) fn eval(ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (expr, focus) = (arg(args, 0), arg(args, 1));
    let JV::Str(source) = expr else {
        if expr.is_undef() {
            return Ok(JV::Undef);
        }
        return Err(JErr::code("D3120", -1));
    };
    let mut input = ev.cur_input.borrow().clone();
    if !focus.is_undef() {
        input = focus.clone();
        if let JV::Arr(a) = &input {
            if !a.flag(F_SEQUENCE) {
                input = JV::jlist_flags(a.items.clone(), F_SEQUENCE | F_OUTER);
            }
        }
    }
    let env = ev.cur_env.borrow().clone();
    ev.eval_source(source, &input, &env)
}

fn json_decode_error() -> JErr {
    JErr::py(
        "JSONDecodeError",
        "Expecting value: line 1 column 1 (char 0)",
    )
}

/// Value produced by `json.loads(json.dumps(v))` for nested values.
pub(crate) fn clone_value(v: &JV) -> JResult<JV> {
    clone_nested(v, 0)
}

fn clone_nested(v: &JV, depth: usize) -> JResult<JV> {
    if depth > 5000 {
        return Err(JErr::py(
            "RecursionError",
            "maximum recursion depth exceeded while encoding a JSON object",
        ));
    }
    Ok(match v {
        JV::Undef | JV::Null => JV::Undef,
        JV::Bool(_) | JV::Int(_) | JV::Big(_) | JV::Float(_) | JV::Str(_) => v.clone(),
        JV::Arr(a) => JV::list(
            a.items
                .iter()
                .map(|i| clone_nested(i, depth + 1))
                .collect::<JResult<_>>()?,
        ),
        JV::Obj(o) => {
            let mut m = new_obj_map();
            for (k, item) in o.map.borrow().iter() {
                m.insert(k.clone(), clone_nested(item, depth + 1)?);
            }
            JV::obj(m)
        }
        JV::Func(f) => match &**f {
            Func::Regex(_) => {
                return Err(JErr::type_error(
                    "Object of type Pattern is not JSON serializable",
                ));
            }
            Func::Next(_) => {
                return Err(JErr::type_error(
                    "Object of type JLambda is not JSON serializable",
                ));
            }
            _ => JV::str(""),
        },
    })
}

/// `Functions.function_clone`.
pub(crate) fn function_clone(arg0: &JV) -> JResult<JV> {
    if arg0.is_undef() {
        return Ok(JV::Undef);
    }
    let mut v = arg0.clone();
    if let JV::Arr(a) = &v {
        if a.flag(F_OUTER) {
            v = a
                .items
                .first()
                .cloned()
                .ok_or_else(crate::eval::index_out_of_range)?;
        }
    }
    match &v {
        JV::Undef => Err(JErr::type_error(
            "the JSON object must be str, bytes or bytearray, not NoneType",
        )),
        JV::Str(s) => match drc_core::json::parse(s) {
            Ok(value) => Ok(crate::convert::from_value(&value)),
            Err(_) => Err(json_decode_error()),
        },
        JV::Int(_) | JV::Big(_) | JV::Float(_) => {
            let text = crate::stringify::format_top_number(&v)?;
            match drc_core::json::parse(&text) {
                Ok(value) => Ok(crate::convert::from_value(&value)),
                Err(_) => Err(json_decode_error()),
            }
        }
        JV::Func(f) if !matches!(**f, Func::Regex(_) | Func::Next(_)) => Err(json_decode_error()),
        other => clone_value(other),
    }
}

pub(super) fn clone(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    function_clone(arg(args, 0))
}
