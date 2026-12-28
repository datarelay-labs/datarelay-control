//! Higher-order functions.

use std::sync::Arc;

use super::arg;
use crate::error::{JErr, JResult};
use crate::eval::{Ev, boolize, py_iter, to_boolean};
use crate::value::{JV, new_obj_map};

fn enumerate(v: &JV) -> JResult<Vec<JV>> {
    py_iter(v)
}

pub(super) fn map(ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (arr, func) = (arg(args, 0), arg(args, 1));
    if arr.is_undef() {
        return Ok(JV::Undef);
    }
    let mut out = Vec::new();
    for (i, item) in enumerate(arr)?.into_iter().enumerate() {
        let fargs = ev.hof_args(func, item, JV::Int(i as i64), arr.clone())?;
        let res = ev.func_apply(func, fargs)?;
        if !res.is_undef() {
            out.push(res);
        }
    }
    Ok(JV::seq(out))
}

pub(super) fn filter(ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (arr, func) = (arg(args, 0), arg(args, 1));
    if arr.is_undef() {
        return Ok(JV::Undef);
    }
    let mut out = Vec::new();
    for (i, item) in enumerate(arr)?.into_iter().enumerate() {
        let fargs = ev.hof_args(func, item.clone(), JV::Int(i as i64), arr.clone())?;
        let res = ev.func_apply(func, fargs)?;
        if to_boolean(&res).unwrap_or(false) {
            out.push(item);
        }
    }
    Ok(JV::seq(out))
}

pub(super) fn single(ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (arr, func) = (arg(args, 0), arg(args, 1));
    if arr.is_undef() {
        return Ok(JV::Undef);
    }
    let mut found = false;
    let mut result = JV::Undef;
    for (i, entry) in enumerate(arr)?.into_iter().enumerate() {
        let mut positive = true;
        if !func.is_undef() {
            let fargs = ev.hof_args(func, entry.clone(), JV::Int(i as i64), arr.clone())?;
            let res = ev.func_apply(func, fargs)?;
            positive = to_boolean(&res).unwrap_or(false);
        }
        if positive {
            if found {
                return Err(JErr::code("D3138", i as i64));
            }
            result = entry;
            found = true;
        }
    }
    if !found {
        return Err(JErr::code("D3139", -1));
    }
    Ok(result)
}

pub(super) fn reduce(ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (sequence, func, init) = (arg(args, 0), arg(args, 1), arg(args, 2));
    if sequence.is_undef() {
        return Ok(JV::Undef);
    }
    let arity = ev.function_arity(func)?;
    if arity < 2 {
        return Err(JErr::code("D3050", 1));
    }
    let items = enumerate(sequence)?;
    let (mut result, mut index) = if init.is_undef() && !items.is_empty() {
        (items[0].clone(), 1)
    } else {
        (init.clone(), 0)
    };
    while index < items.len() {
        let mut fargs = vec![result, items[index].clone()];
        if arity >= 3 {
            fargs.push(JV::Int(index as i64));
        }
        if arity >= 4 {
            fargs.push(sequence.clone());
        }
        result = ev.func_apply(func, fargs)?;
        index += 1;
    }
    Ok(result)
}

fn object_items(v: &JV, method: &str) -> JResult<Vec<(Arc<str>, JV)>> {
    match v {
        JV::Obj(o) => Ok(o
            .map
            .borrow()
            .iter()
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect()),
        other => Err(JErr::py(
            "AttributeError",
            format!(
                "'{}' object has no attribute '{method}'",
                other.py_type_name()
            ),
        )),
    }
}

pub(super) fn sift(ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (obj, func) = (arg(args, 0), arg(args, 1));
    if obj.is_undef() {
        return Ok(JV::Undef);
    }
    let mut result = new_obj_map();
    for (k, v) in object_items(obj, "items")? {
        let fargs = ev.hof_args(func, v.clone(), JV::Str(k.clone()), obj.clone())?;
        if boolize(&ev.func_apply(func, fargs)?) {
            result.insert(k, v);
        }
    }
    if result.is_empty() {
        return Ok(JV::Undef);
    }
    Ok(JV::obj(result))
}

pub(super) fn each(ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (obj, func) = (arg(args, 0), arg(args, 1));
    if obj.is_undef() {
        return Ok(JV::Undef);
    }
    let items: Vec<(JV, JV)> = match obj {
        JV::Arr(a) => a
            .items
            .iter()
            .enumerate()
            .map(|(i, v)| (JV::string(i.to_string()), v.clone()))
            .collect(),
        other => object_items(other, "items")?
            .into_iter()
            .map(|(k, v)| (JV::Str(k), v))
            .collect(),
    };
    let mut out = Vec::new();
    for (key, value) in items {
        let fargs = ev.hof_args(func, value, key, obj.clone())?;
        let res = ev.func_apply(func, fargs)?;
        if !res.is_undef() {
            out.push(res);
        }
    }
    Ok(JV::seq(out))
}
