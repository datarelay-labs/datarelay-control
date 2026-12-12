//! `$string` / `Functions.Encoder` (JSON serialization of runtime values).

use crate::decimal::{Dec, Rounding};
use crate::error::{JErr, JResult};
use crate::value::{F_OUTER, Func, JV};

/// Nesting limit standing in for Python's recursion limit in `json.dumps`.
const MAX_NESTING: usize = 5000;

/// `Functions.string(arg, prettify)`: `Ok(None)` is undefined.
pub(crate) fn string_of(arg: &JV, prettify: bool) -> JResult<Option<String>> {
    let mut arg = arg.clone();
    if let JV::Arr(a) = &arg {
        if a.flag(F_OUTER) {
            arg = a
                .items
                .first()
                .cloned()
                .ok_or_else(|| JErr::py("IndexError", "list index out of range"))?;
        }
    }
    match &arg {
        JV::Undef => Ok(None),
        JV::Str(s) => Ok(Some(s.to_string())),
        _ => Ok(Some(stringify(&arg, prettify)?)),
    }
}

/// `Functions._string`.
pub(crate) fn stringify(arg: &JV, prettify: bool) -> JResult<String> {
    if let JV::Func(f) = arg {
        if !matches!(**f, Func::Regex(_) | Func::Next(_)) {
            return Ok(String::new());
        }
    }
    if arg.is_number() {
        return format_top_number(arg);
    }
    let mut out = String::new();
    encode(arg, prettify, 0, &mut out)?;
    Ok(out)
}

/// Number formatting of `Functions.Encoder.encode` for a top-level number.
pub(crate) fn format_top_number(v: &JV) -> JResult<String> {
    let f = match v {
        JV::Int(i) => Some(*i as f64),
        JV::Big(b) => b.to_f64(),
        JV::Float(f) => {
            if f.is_infinite() {
                None
            } else {
                Some(*f)
            }
        }
        _ => None,
    };
    let Some(mut f) = f else {
        // abs(arg) > sys.float_info.max: remove_exponent(Decimal(arg), Context(prec=15)).
        let d = match v {
            JV::Big(b) => Dec::from_int(b),
            JV::Float(x) => {
                return Ok(if *x > 0.0 {
                    "infinity".into()
                } else {
                    "-infinity".into()
                });
            }
            _ => Dec::zero(),
        };
        return Ok(d
            .normalize(15, Rounding::HalfEven)
            .to_sci_string()
            .to_lowercase());
    };
    if f.is_nan() {
        return Ok("nan".into());
    }
    if f.fract() != 0.0 {
        f = Dec::from_f64(f).fix(15, Rounding::HalfUp).to_f64();
    }
    let repr = drc_core::pyfloat::repr(f);
    let d = Dec::parse(&repr).unwrap_or_else(Dec::zero);
    if f.fract() == 0.0 && f.abs() < 1e21 {
        let i = d.to_int();
        return Ok(i.to_string());
    }
    Ok(d.to_sci_string().to_lowercase())
}

fn not_serializable(name: &str) -> JErr {
    JErr::type_error(format!("Object of type {name} is not JSON serializable"))
}

fn newline(out: &mut String, level: usize) {
    out.push('\n');
    for _ in 0..level {
        out.push_str("  ");
    }
}

/// `json.dumps` (ensure_ascii) of a nested value.
fn encode(v: &JV, pretty: bool, level: usize, out: &mut String) -> JResult<()> {
    if level > MAX_NESTING {
        return Err(JErr::py(
            "RecursionError",
            "maximum recursion depth exceeded while encoding a JSON object",
        ));
    }
    match v {
        JV::Undef | JV::Null => out.push_str("null"),
        JV::Bool(true) => out.push_str("true"),
        JV::Bool(false) => out.push_str("false"),
        JV::Int(i) => out.push_str(&i.to_string()),
        JV::Big(b) => out.push_str(&b.to_string()),
        JV::Float(f) => {
            if f.is_nan() {
                out.push_str("NaN");
            } else if f.is_infinite() {
                out.push_str(if *f > 0.0 { "Infinity" } else { "-Infinity" });
            } else {
                out.push_str(&drc_core::pyfloat::repr(*f));
            }
        }
        JV::Str(s) => write_json_string(out, s),
        JV::Func(f) => match &**f {
            Func::Regex(_) => return Err(not_serializable("Pattern")),
            Func::Next(_) => return Err(not_serializable("JLambda")),
            _ => out.push_str("\"\""),
        },
        JV::Arr(a) => {
            if a.items.is_empty() {
                out.push_str("[]");
                return Ok(());
            }
            out.push('[');
            for (i, item) in a.items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                if pretty {
                    newline(out, level + 1);
                }
                encode(item, pretty, level + 1, out)?;
            }
            if pretty {
                newline(out, level);
            }
            out.push(']');
        }
        JV::Obj(o) => {
            let map = o.map.borrow();
            if map.is_empty() {
                out.push_str("{}");
                return Ok(());
            }
            out.push('{');
            for (i, (k, item)) in map.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                if pretty {
                    newline(out, level + 1);
                }
                write_json_string(out, k);
                out.push_str(if pretty { ": " } else { ":" });
                encode(item, pretty, level + 1, out)?;
            }
            if pretty {
                newline(out, level);
            }
            out.push('}');
        }
    }
    Ok(())
}

/// Append `s` as a JSON string literal with `ensure_ascii=True`, byte-identical to
/// CPython's `json.dumps` (which jsonata-python uses for `$string`).
fn write_json_string(out: &mut String, s: &str) {
    let mut buf = Vec::with_capacity(s.len() + 2);
    drc_core::json::escape_into(&mut buf, s.as_bytes(), true);
    // ensure_ascii output is pure ASCII.
    out.push_str(std::str::from_utf8(&buf).unwrap_or_default());
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn top_level_numbers() {
        assert_eq!(
            format_top_number(&JV::Float(1.0 / 3.0)).unwrap(),
            "0.333333333333333"
        );
        assert_eq!(format_top_number(&JV::Float(0.1 + 0.2)).unwrap(), "0.3");
        assert_eq!(format_top_number(&JV::Int(100)).unwrap(), "100");
        assert_eq!(format_top_number(&JV::Float(1e21)).unwrap(), "1e+21");
        assert_eq!(format_top_number(&JV::Float(1.5e-7)).unwrap(), "1.5e-7");
        assert_eq!(
            format_top_number(&JV::Int(9_007_199_254_740_993)).unwrap(),
            "9007199254740992"
        );
    }
}
