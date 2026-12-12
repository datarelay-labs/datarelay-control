//! Evaluator with jsonpath-ng 1.16 `find` semantics.
//!
//! Every node keeps its context chain, which is what `` `parent` `` and a
//! mid-expression `$` need. Matches expose their concrete path as [`Seg`]s.
//!
//! Dialect notes (the behaviour Data Relay Control mapping configuration was
//! authored and tested against):
//!
//! * `[*]` and `[a:b]` are slices. A slice over a dict or a scalar treats the
//!   value as a one-element list, so `$.a[*]` on `{"a": {...}}` yields the dict
//!   itself at path `a[0]`. A slice over `null` matches nothing.
//! * `*` / `'*'` select all fields of an object (and nothing on other types).
//! * `[n]` indexes lists and (code points of) strings. An out-of-range index
//!   matches nothing.
//! * `` `parent` `` of the root is a `None` item: using it as a *final* match is
//!   an error, using it as the input of a further step simply finds nothing.

use std::rc::Rc;
use std::sync::Arc;

use drc_core::Value;

use crate::error::EvalError;
use crate::parser::Path;

/// One concrete step of a match path.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub enum Seg {
    Field(Arc<str>),
    /// Array index as written in the query (may be negative) or a concrete position.
    Index(i64),
}

/// A matched node: its value and its concrete path from the evaluation root.
#[derive(Debug, Clone)]
pub struct Match {
    pub value: Value,
    pub path: Vec<Seg>,
}

struct Datum {
    value: Value,
    seg: Option<Seg>,
    context: Option<Rc<Datum>>,
}

/// A result item. `None` is the (absent) context of a root node.
type Item = Option<Rc<Datum>>;
type Items = Vec<Item>;

fn child(value: Value, seg: Seg, context: &Rc<Datum>) -> Item {
    Some(Rc::new(Datum {
        value,
        seg: Some(seg),
        context: Some(Rc::clone(context)),
    }))
}

fn path_of(datum: &Rc<Datum>) -> Vec<Seg> {
    let mut segs = Vec::new();
    let mut cur = Some(datum);
    while let Some(d) = cur {
        if let Some(s) = &d.seg {
            segs.push(s.clone());
        }
        cur = d.context.as_ref();
    }
    segs.reverse();
    segs
}

fn to_match(item: &Item) -> Result<Match, EvalError> {
    match item {
        Some(d) => Ok(Match {
            value: d.value.clone(),
            path: path_of(d),
        }),
        None => Err(EvalError::NoParent),
    }
}

/// `DatumInContext.wrap(None)`: a context-free datum holding `null`.
fn datum_of(item: &Item) -> Rc<Datum> {
    match item {
        Some(d) => Rc::clone(d),
        None => Rc::new(Datum {
            value: Value::Null,
            seg: None,
            context: None,
        }),
    }
}

fn start_datum(root: &Value) -> Rc<Datum> {
    Rc::new(Datum {
        value: root.clone(),
        seg: None,
        context: None,
    })
}

/// Evaluate `path` against `root` and return every match in jsonpath-ng order.
pub fn find(path: &Path, root: &Value) -> Result<Vec<Match>, EvalError> {
    eval(path, &Some(start_datum(root)))?
        .iter()
        .map(to_match)
        .collect()
}

/// The first match only; later items are not inspected (like `matches[0]`).
pub fn find_first(path: &Path, root: &Value) -> Result<Option<Match>, EvalError> {
    let items = eval(path, &Some(start_datum(root)))?;
    items.first().map(to_match).transpose()
}

fn eval(path: &Path, item: &Item) -> Result<Items, EvalError> {
    match path {
        Path::Root => Ok(vec![Some(root_of(item))]),
        Path::This => Ok(vec![Some(datum_of(item))]),
        Path::Parent => Ok(vec![datum_of(item).context.clone()]),
        Path::Child(left, right) => {
            let mut out = Vec::new();
            for sub in eval(left, item)? {
                out.extend(eval(right, &sub)?);
            }
            Ok(out)
        }
        Path::Where(left, right) => {
            let mut out = Vec::new();
            for sub in eval(left, item)? {
                if !eval(right, &sub)?.is_empty() {
                    out.push(sub);
                }
            }
            Ok(out)
        }
        Path::WhereNot(left, right) => {
            let mut out = Vec::new();
            for sub in eval(left, item)? {
                if eval(right, &sub)?.is_empty() {
                    out.push(sub);
                }
            }
            Ok(out)
        }
        Path::Descendants(left, right) => descendants(left, right, item),
        Path::Union(left, right) => {
            let mut out = eval(left, item)?;
            out.extend(eval(right, item)?);
            Ok(out)
        }
        Path::Intersect(_, _) => Err(EvalError::IntersectNotImplemented),
        Path::Fields(names) => Ok(fields(names, &datum_of(item))),
        Path::Index(indices) => Ok(index(indices, &datum_of(item))),
        Path::Slice { start, end, step } => slice(*start, *end, *step, &datum_of(item)),
    }
}

/// `Root.find`: climb to the node without a context (a `None` item is a root holding `null`).
fn root_of(item: &Item) -> Rc<Datum> {
    let datum = datum_of(item);
    let mut cur = &datum;
    while let Some(ctx) = &cur.context {
        cur = ctx;
    }
    Rc::new(Datum {
        value: cur.value.clone(),
        seg: None,
        context: None,
    })
}

fn descendants(left: &Path, right: &Path, item: &Item) -> Result<Items, EvalError> {
    let mut stack: Items = eval(left, item)?;
    stack.reverse();
    let mut matches = Vec::new();
    while let Some(entry) = stack.pop() {
        // A `None` left match has no `.value`: jsonpath-ng raises here.
        let Some(node) = entry else {
            return Err(EvalError::NoParent);
        };
        matches.extend(eval(right, &Some(Rc::clone(&node)))?);
        match &node.value {
            Value::Array(items) => {
                for (i, v) in items.iter().enumerate().rev() {
                    stack.push(child(v.clone(), Seg::Index(i as i64), &node));
                }
            }
            Value::Object(map) => {
                for (k, v) in map.iter().rev() {
                    stack.push(child(v.clone(), Seg::Field(Arc::clone(k)), &node));
                }
            }
            _ => {}
        }
    }
    Ok(matches)
}

fn fields(names: &[String], datum: &Rc<Datum>) -> Items {
    let Value::Object(map) = &datum.value else {
        return Vec::new();
    };
    if names.iter().any(|n| n == "*") {
        return map
            .iter()
            .map(|(k, v)| child(v.clone(), Seg::Field(Arc::clone(k)), datum))
            .collect();
    }
    names
        .iter()
        .filter_map(|name| {
            map.get_key_value(name.as_str())
                .map(|(k, v)| child(v.clone(), Seg::Field(Arc::clone(k)), datum))
        })
        .collect()
}

fn index(indices: &[i64], datum: &Rc<Datum>) -> Items {
    match &datum.value {
        Value::Array(items) if !items.is_empty() => {
            let len = items.len() as i64;
            indices
                .iter()
                .filter(|&&i| -len <= i && i < len)
                .map(|&i| {
                    let pos = if i < 0 { len + i } else { i } as usize;
                    child(items[pos].clone(), Seg::Index(i), datum)
                })
                .collect()
        }
        Value::Str(text) if !text.is_empty() => {
            let chars: Vec<char> = text.chars().collect();
            let len = chars.len() as i64;
            indices
                .iter()
                .filter(|&&i| -len <= i && i < len)
                .map(|&i| {
                    let pos = if i < 0 { len + i } else { i } as usize;
                    child(Value::str(chars[pos].to_string()), Seg::Index(i), datum)
                })
                .collect()
        }
        _ => Vec::new(),
    }
}

fn slice(
    start: Option<i64>,
    end: Option<i64>,
    step: Option<i64>,
    datum: &Rc<Datum>,
) -> Result<Items, EvalError> {
    if step == Some(0) {
        return Err(EvalError::SliceStepZero);
    }
    // Dicts and scalars are coerced to a one-element list that keeps the
    // original node's path and context.
    let list_datum;
    let (owner, items): (&Rc<Datum>, Vec<Value>) = match &datum.value {
        Value::Null | Value::Opaque(_) => return Ok(Vec::new()),
        Value::Array(items) => (datum, items.as_ref().clone()),
        other => {
            list_datum = Rc::new(Datum {
                value: Value::array(vec![other.clone()]),
                seg: datum.seg.clone(),
                context: datum.context.clone(),
            });
            (&list_datum, vec![other.clone()])
        }
    };
    let positions: Vec<i64> = if start.is_none() && end.is_none() && step.is_none() {
        (0..items.len() as i64).collect()
    } else {
        slice_indices(items.len() as i64, start, end, step.unwrap_or(1))
    };
    Ok(positions
        .into_iter()
        .map(|i| child(items[i as usize].clone(), Seg::Index(i), owner))
        .collect())
}

/// Positions selected by Python's `range(0, len)[start:end:step]` (`step != 0`).
#[must_use]
pub fn slice_indices(len: i64, start: Option<i64>, end: Option<i64>, step: i64) -> Vec<i64> {
    let (lower, upper) = if step > 0 { (0, len) } else { (-1, len - 1) };
    let clamp = |v: i64| -> i64 {
        if v < 0 {
            let v = v.saturating_add(len);
            if v < lower { lower } else { v }
        } else if v > upper {
            upper
        } else {
            v
        }
    };
    let (mut i, stop) = if step > 0 {
        (start.map_or(0, clamp), end.map_or(len, clamp))
    } else {
        (start.map_or(len - 1, clamp), end.map_or(-1, clamp))
    };
    let mut out = Vec::new();
    if step > 0 {
        while i < stop {
            out.push(i);
            i = i.saturating_add(step);
        }
    } else {
        while i > stop {
            out.push(i);
            i = i.saturating_add(step);
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::parser::parse;
    use drc_core::json;

    fn run(path: &str, doc: &str) -> Vec<(String, Vec<Seg>)> {
        let value = json::parse(doc).unwrap();
        find(&parse(path).unwrap(), &value)
            .unwrap()
            .into_iter()
            .map(|m| (json::dumps_compact(&m.value).unwrap(), m.path))
            .collect()
    }

    fn vals(path: &str, doc: &str) -> Vec<String> {
        run(path, doc).into_iter().map(|(v, _)| v).collect()
    }

    #[test]
    fn python_slice_semantics() {
        assert_eq!(slice_indices(5, Some(1), Some(4), 1), [1, 2, 3]);
        assert_eq!(slice_indices(5, None, None, -1), [4, 3, 2, 1, 0]);
        assert_eq!(slice_indices(5, Some(-2), None, 1), [3, 4]);
        assert_eq!(slice_indices(5, Some(10), None, 1), Vec::<i64>::new());
        assert_eq!(slice_indices(5, Some(3), Some(0), -2), [3, 1]);
        assert_eq!(slice_indices(5, None, None, 2), [0, 2, 4]);
    }

    #[test]
    fn field_index_wildcard() {
        let doc = r#"{"a":{"b":[10,20,30]},"c":1}"#;
        assert_eq!(vals("$.a.b[1]", doc), ["20"]);
        assert_eq!(vals("$.a.b[-1]", doc), ["30"]);
        assert_eq!(vals("$.a.b[5]", doc), Vec::<String>::new());
        assert_eq!(vals("$.a.b[*]", doc), ["10", "20", "30"]);
        assert_eq!(vals("$.*", doc), [r#"{"b":[10,20,30]}"#, "1"]);
        assert_eq!(vals("$['*']", doc), [r#"{"b":[10,20,30]}"#, "1"]);
        assert_eq!(vals("a.b[0,2]", doc), ["10", "30"]);
        assert_eq!(vals("$['a']['b'][1:]", doc), ["20", "30"]);
    }

    #[test]
    fn slice_over_dict_or_scalar_is_a_one_element_list() {
        let r = run("$.a[*]", r#"{"a":{"k":1}}"#);
        assert_eq!(r[0].0, r#"{"k":1}"#);
        assert_eq!(r[0].1, [Seg::Field(Arc::from("a")), Seg::Index(0)]);
        assert_eq!(vals("$.a[*]", r#"{"a":5}"#), ["5"]);
        assert_eq!(vals("$.a[-2:]", r#"{"a":"x"}"#), [r#""x""#]);
        assert!(vals("$.a[1:]", r#"{"a":"x"}"#).is_empty());
        assert!(vals("$.a[*]", r#"{"a":null}"#).is_empty());
        assert_eq!(vals("$[*]", r#"{"a":null}"#), [r#"{"a":null}"#]);
    }

    #[test]
    fn slice_step_zero_is_an_error() {
        let value = json::parse("[1,2]").unwrap();
        assert_eq!(
            find(&parse("$[::0]").unwrap(), &value).unwrap_err(),
            EvalError::SliceStepZero
        );
    }

    #[test]
    fn match_paths_keep_negative_query_indices() {
        let r = run("$.a[-1]", r#"{"a":[1,2,3]}"#);
        assert_eq!(r[0].1, [Seg::Field(Arc::from("a")), Seg::Index(-1)]);
    }

    #[test]
    fn indexing_strings_and_other_shapes() {
        assert_eq!(vals("$.s[1]", r#"{"s":"abc"}"#), [r#""b""#]);
        assert_eq!(vals("$.s[-1]", r#"{"s":"abc"}"#), [r#""c""#]);
        assert!(vals("$.s[3]", r#"{"s":"abc"}"#).is_empty());
        assert!(vals("$[0]", r#"{"a":1}"#).is_empty());
        assert!(vals("$.n[0]", r#"{"n":7}"#).is_empty());
    }

    #[test]
    fn descendants_visit_document_order() {
        let doc = r#"{"x":1,"n":{"x":2,"l":[{"x":3}]}}"#;
        assert_eq!(vals("$..x", doc), ["1", "2", "3"]);
    }

    #[test]
    fn where_and_wherenot() {
        let doc = r#"{"a":[{"k":1,"v":"p"},{"v":"q"}]}"#;
        assert_eq!(vals("$.a[*] where k", doc), [r#"{"k":1,"v":"p"}"#]);
        assert_eq!(vals("$.a[*] wherenot k", doc), [r#"{"v":"q"}"#]);
    }

    #[test]
    fn parent_and_inner_root() {
        let doc = r#"{"a":{"b":1},"z":9}"#;
        assert_eq!(vals("$.a.b.`parent`", doc), [r#"{"b":1}"#]);
        assert_eq!(vals("$.a.b.$.z", doc), ["9"]);
        // `parent` of the root is only an error when it is the final match.
        assert!(find(&parse("`parent`").unwrap(), &json::parse("{}").unwrap()).is_err());
        assert!(vals("`parent`.a", "{}").is_empty());
    }

    #[test]
    fn non_matching_shapes_yield_nothing() {
        assert!(vals("$.a", "[1,2]").is_empty());
        assert!(vals("$[0]", "[]").is_empty());
        assert_eq!(vals("$.a.0", r#"{"a":{"0":"zero"}}"#), [r#""zero""#]);
    }
}
