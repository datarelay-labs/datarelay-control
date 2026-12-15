//! `$formatNumber` (XPath picture strings, decimal arithmetic) and `$formatBase`.

use super::arg;
use crate::bigint::BigInt;
use crate::decimal::{Dec, PREC, Rounding};
use crate::error::{JErr, JResult};
use crate::eval::Ev;
use crate::number::{overflow_error, py_int_of_float};
use crate::value::{JV, to_big};

fn fmt_option(opts: &JV, key: &str, default: &str) -> String {
    match opts {
        JV::Obj(o) => match o.map.borrow().get(key) {
            Some(JV::Str(s)) => s.to_string(),
            Some(JV::Undef) | None => {
                if o.map.borrow().contains_key(key) {
                    "None".to_string()
                } else {
                    default.to_string()
                }
            }
            Some(other) => other.py_str(),
        },
        _ => default.to_string(),
    }
}

fn err(code: &str) -> JErr {
    JErr::code(code, -1)
}

struct Fmt<'a> {
    digits_family: &'a [char],
    optional_digit: &'a str,
    grouping_separator: &'a str,
}

fn in_family(f: &Fmt, c: char) -> bool {
    f.digits_family.contains(&c)
}

/// `Functions.format_digits`.
fn format_digits(digits: &str, fmt: &str, f: &Fmt) -> JResult<String> {
    let mut result: Vec<String> = Vec::new();
    let mut iter = digits.chars().rev();
    let mut num_digit = iter.next();
    let digit = |c: char| f.digits_family[(c as u32 - 48) as usize].to_string();
    let is_opt = |c: char| f.optional_digit == c.to_string();
    for fmt_char in fmt.chars().rev() {
        if in_family(f, fmt_char) || is_opt(fmt_char) {
            if let Some(d) = num_digit {
                result.push(digit(d));
                num_digit = iter.next();
            } else if !is_opt(fmt_char) {
                result.push(f.digits_family[0].to_string());
            }
        } else {
            let last = result.last();
            let bad = match last {
                None => true,
                Some(l) => {
                    let in_fam =
                        l.chars().count() == 1 && l.chars().next().is_some_and(|c| in_family(f, c));
                    !in_fam && !f.grouping_separator.is_empty() && l != f.grouping_separator
                }
            };
            if bad {
                return Err(err("invalid grouping in picture argument"));
            }
            result.push(fmt_char.to_string());
        }
    }
    if num_digit.is_some() {
        let mut seps: Vec<char> = Vec::new();
        for x in fmt.chars() {
            if !in_family(f, x) && !is_opt(x) && !seps.contains(&x) {
                seps.push(x);
            }
        }
        let mut separator = String::new();
        let repeat = if seps.len() == 1 {
            separator = seps[0].to_string();
            let chunks: Vec<&str> = fmt.split(seps[0]).collect();
            let last_len = chunks[chunks.len() - 1].chars().count();
            if chunks[0].chars().count() > last_len {
                None
            } else if chunks[1..chunks.len() - 1]
                .iter()
                .all(|c| c.chars().count() == last_len)
            {
                Some(last_len + 1)
            } else {
                None
            }
        } else {
            None
        };
        while let Some(d) = num_digit {
            if let Some(r) = repeat {
                if (result.len() + 1) % r == 0 {
                    result.push(separator.clone());
                }
            }
            result.push(digit(d));
            num_digit = iter.next();
        }
    }
    if !f.grouping_separator.is_empty() {
        let joined: String = result.iter().rev().map(String::as_str).collect();
        let gs: Vec<char> = f.grouping_separator.chars().collect();
        return Ok(joined.trim_start_matches(|c| gs.contains(&c)).to_string());
    }
    while result
        .last()
        .is_some_and(|l| !l.chars().all(char::is_alphanumeric))
    {
        result.pop();
    }
    Ok(result.iter().rev().map(String::as_str).collect())
}

/// `Functions.decimal_to_string`.
fn decimal_to_string(d: &Dec) -> String {
    let digits = &d.coef;
    let exponent = d.exp;
    let mut result = if exponent == 0 {
        digits.clone()
    } else if exponent > 0 {
        format!("{digits}{}", "0".repeat(exponent as usize))
    } else {
        let n = digits.len() as i64 + exponent;
        let mut r = if n > 0 {
            digits[..n as usize].to_string()
        } else {
            String::new()
        };
        if r.is_empty() {
            r = "0".into();
        }
        r.push('.');
        if digits.len() as i64 >= -exponent {
            r.push_str(&digits[n as usize..]);
        } else {
            r.push_str(&"0".repeat((-exponent - digits.len() as i64) as usize));
            r.push_str(digits);
        }
        r
    };
    if d.neg {
        result.insert(0, '-');
    }
    result
}

pub(super) fn format_number(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (value, picture, options) = (arg(args, 0), arg(args, 1), arg(args, 2));
    if matches!(options, JV::Null) {
        return Err(JErr::py(
            "AttributeError",
            "'NullValue' object has no attribute 'get'",
        ));
    }
    let JV::Str(picture) = picture else {
        return Err(JErr::py(
            "AttributeError",
            format!(
                "'{}' object has no attribute 'split'",
                picture.py_type_name()
            ),
        ));
    };
    let pattern_separator = fmt_option(options, "pattern-separator", ";");
    let sub_pictures: Vec<&str> = picture.split(pattern_separator.as_str()).collect();
    if sub_pictures.len() > 2 {
        return Err(err("D3080"));
    }
    let decimal_separator = fmt_option(options, "decimal-separator", ".");
    if sub_pictures
        .iter()
        .any(|p| p.matches(decimal_separator.as_str()).count() > 1)
    {
        return Err(err("D3081"));
    }
    let percent_sign = fmt_option(options, "percent", "%");
    if sub_pictures
        .iter()
        .any(|p| p.matches(percent_sign.as_str()).count() > 1)
    {
        return Err(err("D3082"));
    }
    let per_mille_sign = fmt_option(options, "per-mille", "\u{2030}");
    if sub_pictures
        .iter()
        .any(|p| p.matches(per_mille_sign.as_str()).count() > 1)
    {
        return Err(err("D3083"));
    }
    if sub_pictures.iter().any(|p| {
        p.matches(percent_sign.as_str()).count() + p.matches(per_mille_sign.as_str()).count() > 1
    }) {
        return Err(JErr::code("D3084", 0));
    }
    let zero_digit = fmt_option(options, "zero-digit", "0");
    let optional_digit = fmt_option(options, "digit", "#");
    let zero = zero_digit.chars().next().unwrap_or('0') as u32;
    let digits_family: Vec<char> = (0..10).filter_map(|i| char::from_u32(zero + i)).collect();
    let family_str: String = digits_family.iter().collect();
    if sub_pictures.iter().any(|p| {
        !p.contains(optional_digit.as_str()) && !digits_family.iter().any(|c| p.contains(*c))
    }) {
        return Err(err("D3085"));
    }
    let grouping_separator = fmt_option(options, "grouping-separator", ",");
    let adjacent: Vec<char> = grouping_separator
        .chars()
        .chain(decimal_separator.chars())
        .collect();
    if sub_pictures.iter().any(|p| {
        let cs: Vec<char> = p.chars().collect();
        cs.windows(2)
            .any(|w| adjacent.contains(&w[0]) && adjacent.contains(&w[1]))
    }) {
        return Err(err("D3087"));
    }
    if sub_pictures.iter().any(|s| {
        s.split(decimal_separator.as_str())
            .any(|x| x.ends_with(grouping_separator.as_str()))
    }) {
        return Err(err("D3088"));
    }
    let active: Vec<char> = format!(
        "{family_str}{decimal_separator}{grouping_separator}{pattern_separator}{optional_digit}"
    )
    .chars()
    .collect();
    let exponent_separator = fmt_option(options, "exponent-separator", "e");
    let exp_chars: Vec<char> = exponent_separator.chars().collect();
    // `(?<=[active])<exp>[active]`: positions (char index of the separator) of matches.
    let find_exp = |p: &str| -> Vec<usize> {
        let cs: Vec<char> = p.chars().collect();
        let mut out = Vec::new();
        let mut i = 1;
        while i + exp_chars.len() < cs.len() + 1 {
            if i + exp_chars.len() < cs.len()
                && active.contains(&cs[i - 1])
                && cs[i..i + exp_chars.len()] == exp_chars[..]
                && active.contains(&cs[i + exp_chars.len()])
            {
                out.push(i);
                i += exp_chars.len() + 1;
            } else {
                i += 1;
            }
        }
        out
    };
    let mut has_exponent_pattern = false;
    for p in &sub_pictures {
        for start in find_exp(p) {
            if p.contains(percent_sign.as_str()) || p.contains(per_mille_sign.as_str()) {
                return Err(err("D3092"));
            }
            let cs: Vec<char> = p.chars().collect();
            let end = start + exp_chars.len() + 1;
            let tail = &cs[end - 1..];
            if tail.iter().any(|c| !digits_family.contains(c)) {
                let mut has_suffix = false;
                for ch in tail {
                    if digits_family.contains(ch) {
                        if has_suffix {
                            return Err(err("D3093"));
                        }
                    } else if active.contains(ch) {
                        return Err(err("D3086"));
                    } else {
                        has_suffix = true;
                    }
                }
            }
            has_exponent_pattern = true;
        }
    }
    let mut value = match value {
        JV::Undef => return Ok(JV::Undef),
        JV::Float(f) => {
            if f.is_nan() {
                return Ok(JV::string(fmt_option(options, "NaN", "NaN")));
            }
            Dec::from_f64(*f)
        }
        JV::Int(_) | JV::Big(_) => {
            if let JV::Big(b) = value {
                if b.to_f64().is_none() {
                    return Err(overflow_error());
                }
            }
            Dec::from_int(&to_big(value))
        }
        JV::Bool(b) => Dec::from_i64(i64::from(*b)),
        other => {
            return Err(JErr::type_error(format!(
                "must be real number, not {}",
                other.py_type_name()
            )));
        }
    };
    let minus_sign = fmt_option(options, "minus-sign", "-");
    let mut prefix = String::new();
    let mut subpic: String = if !value.is_negative_nonzero() {
        sub_pictures[0].to_string()
    } else {
        if sub_pictures.len() == 1 {
            prefix = minus_sign;
        }
        sub_pictures[sub_pictures.len() - 1].to_string()
    };
    match subpic.char_indices().find(|(_, c)| active.contains(c)) {
        Some((k, _)) => {
            prefix.push_str(&subpic[..k]);
            subpic = subpic[k..].to_string();
        }
        None => {
            prefix.push_str(&subpic);
            subpic.clear();
        }
    }
    let suffix;
    if subpic.is_empty() {
        suffix = String::new();
    } else if subpic.ends_with(percent_sign.as_str()) {
        suffix = percent_sign.clone();
        subpic.truncate(subpic.len() - percent_sign.len());
        value = scale(&value, 100);
    } else if subpic.ends_with(per_mille_sign.as_str()) {
        suffix = per_mille_sign.clone();
        subpic.truncate(subpic.len() - per_mille_sign.len());
        value = scale(&value, 1000);
    } else {
        match subpic
            .char_indices()
            .rev()
            .find(|(_, c)| active.contains(c))
        {
            Some((k, c)) => {
                let idx = k + c.len_utf8();
                suffix = subpic[idx..].to_string();
                subpic.truncate(idx);
            }
            None => {
                suffix = subpic.clone();
                subpic.clear();
            }
        }
    }
    let mut exp_fmt: Option<String> = None;
    if has_exponent_pattern {
        if let Some(&start) = find_exp(&subpic).first() {
            let cs: Vec<char> = subpic.chars().collect();
            exp_fmt = Some(cs[start + 1..].iter().collect());
            subpic = cs[..start].iter().collect();
        }
    }
    let mut fmt_tokens: Vec<String> = subpic
        .split(decimal_separator.as_str())
        .map(str::to_string)
        .collect();
    if fmt_tokens.iter().all(String::is_empty) {
        return Err(err("both integer and fractional parts are empty"));
    }
    let mut exp_value: i64 = 0;
    if exp_fmt.as_deref().is_some_and(|e| !e.is_empty()) && !value.is_zero() {
        let num_digits = fmt_tokens[0]
            .chars()
            .filter(|c| digits_family.contains(c))
            .count() as i64;
        let one = Dec::from_i64(1);
        let ten = Dec::from_i64(10);
        let limit = Dec::from_int(
            &BigInt::parse(&format!("1{}", "0".repeat(num_digits as usize)))
                .unwrap_or_else(BigInt::zero),
        );
        if value.abs().cmp_num(&one) == std::cmp::Ordering::Greater {
            let mut v = value.abs();
            while v.cmp_num(&limit) == std::cmp::Ordering::Greater {
                exp_value += 1;
                v = v.div_small(10);
            }
            if num_digits == 0 {
                if fmt_tokens.len() == 1 {
                    fmt_tokens.push(zero_digit.clone());
                } else if fmt_tokens.last().is_some_and(String::is_empty) {
                    let n = fmt_tokens.len();
                    fmt_tokens[n - 1] = zero_digit.clone();
                }
            }
        } else if fmt_tokens.len() > 1
            && fmt_tokens.last().is_some_and(|t| !t.is_empty())
            && !value.is_negative_nonzero()
        {
            let mut v = value.abs().mul(&ten);
            while v.cmp_num(&limit) == std::cmp::Ordering::Less {
                exp_value -= 1;
                v = v.mul(&ten);
            }
        } else {
            let mut v = value.abs().mul(&ten);
            while v.cmp_num(&ten) == std::cmp::Ordering::Less {
                exp_value -= 1;
                v = v.mul(&ten);
            }
        }
        if exp_value != 0 {
            value = value.mul(&Dec::pow10(-exp_value));
        }
    }
    let target_exp = if fmt_tokens.len() == 1 || fmt_tokens.last().is_some_and(String::is_empty) {
        0
    } else {
        let count = fmt_tokens[fmt_tokens.len() - 1]
            .chars()
            .filter(|c| digits_family.contains(c) || optional_digit == c.to_string())
            .count() as i64;
        -(count.max(1))
    };
    let positive = !value.neg && !value.is_zero();
    if let Ok(q) = value.quantize(
        target_exp,
        if positive {
            Rounding::HalfUp
        } else {
            Rounding::HalfDown
        },
        PREC,
    ) {
        value = q;
    }
    let text = decimal_to_string(&value);
    let chunks: Vec<String> = text
        .trim_start_matches('-')
        .split('.')
        .map(str::to_string)
        .collect();
    let f = Fmt {
        digits_family: &digits_family,
        optional_digit: &optional_digit,
        grouping_separator: &grouping_separator,
    };
    let mut result = format_digits(&chunks[0], &fmt_tokens[0], &f)?;
    if fmt_tokens.len() > 1 && !fmt_tokens[0].is_empty() {
        let mut has_decimal_digit = false;
        for ch in fmt_tokens[0].chars() {
            if digits_family.contains(&ch) {
                has_decimal_digit = true;
            } else if optional_digit == ch.to_string() && has_decimal_digit {
                return Err(err("D3090"));
            }
        }
    }
    let last_token = fmt_tokens[fmt_tokens.len() - 1].clone();
    if fmt_tokens.len() > 1 && !last_token.is_empty() {
        let mut has_optional_digit = false;
        for ch in last_token.chars() {
            if optional_digit == ch.to_string() {
                has_optional_digit = true;
            } else if digits_family.contains(&ch) && has_optional_digit {
                return Err(err("D3091"));
            }
        }
        let frac = chunks.get(1).cloned().unwrap_or_else(|| zero_digit.clone());
        let mut decimal_part = format_digits(&frac, &last_token, &f)?;
        for ch in last_token.chars().rev() {
            if optional_digit == ch.to_string() {
                if decimal_part.ends_with(zero_digit.as_str()) && !decimal_part.is_empty() {
                    let mut cs: Vec<char> = decimal_part.chars().collect();
                    cs.pop();
                    decimal_part = cs.into_iter().collect();
                }
            } else {
                if decimal_part.is_empty() {
                    decimal_part = zero_digit.clone();
                }
                break;
            }
        }
        if !decimal_part.is_empty() {
            result.push_str(&decimal_separator);
            result.push_str(&decimal_part);
            if fmt_tokens[0].is_empty() && result.starts_with(zero_digit.as_str()) {
                let zs: Vec<char> = zero_digit.chars().collect();
                result = result.trim_start_matches(|c| zs.contains(&c)).to_string();
            }
        }
    }
    if let Some(ef) = exp_fmt.filter(|e| !e.is_empty()) {
        let exp_digits = format_digits(&exp_value.unsigned_abs().to_string(), &ef, &f)?;
        if exp_value >= 0 {
            result.push_str(&format!("{exponent_separator}{exp_digits}"));
        } else {
            result.push_str(&format!("{exponent_separator}-{exp_digits}"));
        }
    }
    Ok(JV::string(format!("{prefix}{result}{suffix}")))
}

/// Percent / per-mille scaling.
fn scale(value: &Dec, factor: i64) -> Dec {
    if value.exp < 0 {
        value.mul(&Dec::from_i64(factor))
    } else {
        let i = value.to_int().mul(&BigInt::from_i64(factor));
        Dec::from_int(&i)
    }
}

pub(super) fn format_base(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (value, radix) = (arg(args, 0), arg(args, 1));
    if value.is_undef() {
        return Ok(JV::Undef);
    }
    let text = match value {
        JV::Float(f) => drc_core::pyfloat::repr(*f),
        // `Decimal(str(NULL_VALUE))` is a conversion error.
        JV::Null => {
            return Err(JErr::py(
                "InvalidOperation",
                "[<class 'decimal.ConversionSyntax'>]",
            ));
        }
        other => to_big(other).to_string(),
    };
    let rounded = Dec::parse(&text)
        .ok_or_else(crate::decimal::invalid_operation)?
        .quantize(0, Rounding::HalfEven, PREC)?
        .to_f64();
    let radix = match radix {
        JV::Undef => 10,
        other => super::py_int_i64(other)?,
    };
    if !(2..=36).contains(&radix) {
        return Err(JErr::code("D3100", radix));
    }
    let n = to_big(&py_int_of_float(rounded)?);
    Ok(JV::string(base_repr(&n, radix as u32).to_lowercase()))
}

fn base_repr(number: &BigInt, base: u32) -> String {
    const DIGITS: &[u8] = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ";
    let mut num = number.abs();
    let mut res = Vec::new();
    while !num.is_zero() {
        let (q, r) = num.divmod_small(base);
        res.push(DIGITS[r as usize]);
        num = q;
    }
    if number.is_negative() {
        res.push(b'-');
    }
    if res.is_empty() {
        res.push(b'0');
    }
    res.reverse();
    String::from_utf8(res).unwrap_or_default()
}
