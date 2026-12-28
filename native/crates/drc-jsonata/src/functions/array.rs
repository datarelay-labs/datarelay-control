//! Array functions, including a faithful port of CPython's list sort.
//!
//! JSONata comparators are frequently inconsistent (`function($a,$b){$a > $b}`
//! returns `-1` for equal elements in both orders), so the resulting order of
//! "equal" elements depends on the exact comparisons the sort performs. The
//! sort below reproduces CPython 3.12's `listsort` (run detection, binary
//! insertion, powersort merge policy, galloping) so that results match.

use super::arg;
use crate::error::{JErr, JResult};
use crate::eval::{Ev, append as seq_append};
use crate::functions::py_int_i64;
use crate::value::{JV, num_cmp, py_eq};

pub(super) fn zip(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    if args.iter().any(JV::is_undef) {
        return Ok(JV::list(Vec::new()));
    }
    let lists: Vec<Vec<JV>> = args
        .iter()
        .map(|a| match a {
            JV::Arr(x) => Ok(x.items.clone()),
            JV::Str(s) => Ok(s.chars().map(|c| JV::string(c.to_string())).collect()),
            JV::Obj(o) => Ok(o.map.borrow().keys().map(|k| JV::Str(k.clone())).collect()),
            other => Err(JErr::type_error(format!(
                "'{}' object is not iterable",
                other.py_type_name()
            ))),
        })
        .collect::<JResult<_>>()?;
    let n = lists.iter().map(Vec::len).min().unwrap_or(0);
    let out = (0..n)
        .map(|i| JV::list(lists.iter().map(|l| l[i].clone()).collect()))
        .collect();
    Ok(JV::list(out))
}

pub(super) fn append(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    Ok(seq_append(arg(args, 0), arg(args, 1)))
}

fn py_len(v: &JV) -> JResult<usize> {
    match v {
        JV::Arr(a) => Ok(a.items.len()),
        JV::Str(s) => Ok(s.chars().count()),
        JV::Obj(o) => Ok(o.map.borrow().len()),
        other => Err(JErr::type_error(format!(
            "object of type '{}' has no len()",
            other.py_type_name()
        ))),
    }
}

fn py_list(v: &JV) -> JResult<Vec<JV>> {
    crate::eval::py_iter(v)
}

pub(super) fn reverse(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let arr = arg(args, 0);
    if arr.is_undef() {
        return Ok(JV::Undef);
    }
    if py_len(arr)? <= 1 {
        return Ok(arr.clone());
    }
    let mut items = py_list(arr)?;
    items.reverse();
    Ok(JV::list(items))
}

pub(super) fn shuffle(ev: &Ev, args: &[JV]) -> JResult<JV> {
    let arr = arg(args, 0);
    if arr.is_undef() {
        return Ok(JV::Undef);
    }
    if py_len(arr)? <= 1 {
        return Ok(arr.clone());
    }
    let mut items = py_list(arr)?;
    for i in (1..items.len()).rev() {
        let mut x = ev.rng.get();
        x ^= x >> 12;
        x ^= x << 25;
        x ^= x >> 27;
        ev.rng.set(x);
        let j = (x.wrapping_mul(0x2545_F491_4F6C_DD1D) % (i as u64 + 1)) as usize;
        items.swap(i, j);
    }
    Ok(JV::list(items))
}

pub(super) fn distinct(_ev: &Ev, args: &[JV]) -> JResult<JV> {
    let arr = arg(args, 0);
    let JV::Arr(a) = arr else {
        return Ok(arr.clone());
    };
    if a.items.len() <= 1 {
        return Ok(arr.clone());
    }
    let mut results: Vec<JV> = Vec::new();
    for el in &a.items {
        if !results.iter().any(|r| py_eq(r, el)) {
            results.push(el.clone());
        }
    }
    Ok(if a.jlist {
        JV::seq(results)
    } else {
        JV::list(results)
    })
}

/// Python `a < b` (used by `sorted()` without a comparator).
pub(crate) fn py_lt(a: &JV, b: &JV) -> JResult<bool> {
    let numeric = |v: &JV| matches!(v, JV::Int(_) | JV::Big(_) | JV::Float(_) | JV::Bool(_));
    match (a, b) {
        (JV::Str(x), JV::Str(y)) => Ok(x < y),
        (JV::Arr(x), JV::Arr(y)) => {
            for (p, q) in x.items.iter().zip(y.items.iter()) {
                if !py_eq(p, q) {
                    return py_lt(p, q);
                }
            }
            Ok(x.items.len() < y.items.len())
        }
        _ if numeric(a) && numeric(b) => {
            let n = |v: &JV| match v {
                JV::Bool(t) => JV::Int(i64::from(*t)),
                o => o.clone(),
            };
            Ok(num_cmp(&n(a), &n(b)) == Some(std::cmp::Ordering::Less))
        }
        _ => Err(JErr::type_error(format!(
            "'<' not supported between instances of '{}' and '{}'",
            a.py_type_name(),
            b.py_type_name()
        ))),
    }
}

/// `int(res)` of a comparator result.
fn comparator_int(res: &JV) -> JResult<i64> {
    match res {
        JV::Bool(b) => Ok(if *b { 1 } else { -1 }),
        other => py_int_i64(other),
    }
}

pub(super) fn sort(ev: &Ev, args: &[JV]) -> JResult<JV> {
    let (arr, comparator) = (arg(args, 0), arg(args, 1));
    if arr.is_undef() {
        return Ok(JV::Undef);
    }
    if py_len(arr)? <= 1 {
        return Ok(arr.clone());
    }
    let mut items = py_list(arr)?;
    if comparator.is_undef() {
        listsort(&mut items, &mut |a, b| py_lt(a, b))?;
    } else {
        listsort(&mut items, &mut |a, b| {
            let res = ev.func_apply(comparator, vec![a.clone(), b.clone()])?;
            Ok(comparator_int(&res)? < 0)
        })?;
    }
    Ok(JV::list(items))
}

/// `Functions.sort(input, comparator)` with a native comparator returning an int.
pub(crate) fn sort_with(input: &JV, cmp: &mut dyn FnMut(&JV, &JV) -> JResult<i64>) -> JResult<JV> {
    if input.is_undef() {
        return Ok(JV::Undef);
    }
    if py_len(input)? <= 1 {
        return Ok(input.clone());
    }
    let mut items = py_list(input)?;
    listsort(&mut items, &mut |a, b| Ok(cmp(a, b)? < 0))?;
    Ok(JV::list(items))
}

// ----- CPython 3.12 listsort -----

type Lt<'a> = dyn FnMut(&JV, &JV) -> JResult<bool> + 'a;

const MIN_GALLOP: usize = 7;

struct Run {
    base: usize,
    len: usize,
    power: i32,
}

struct MergeState {
    min_gallop: usize,
    pending: Vec<Run>,
    listlen: usize,
}

fn compute_minrun(mut n: usize) -> usize {
    let mut r = 0;
    while n >= 64 {
        r |= n & 1;
        n >>= 1;
    }
    n + r
}

/// Returns the run length and whether it is strictly descending.
fn count_run(a: &[JV], lo: usize, hi: usize, lt: &mut Lt) -> JResult<(usize, bool)> {
    if lo + 1 == hi {
        return Ok((1, false));
    }
    let mut n = 2;
    if lt(&a[lo + 1], &a[lo])? {
        let mut i = lo + 2;
        while i < hi {
            if !lt(&a[i], &a[i - 1])? {
                break;
            }
            i += 1;
            n += 1;
        }
        Ok((n, true))
    } else {
        let mut i = lo + 2;
        while i < hi {
            if lt(&a[i], &a[i - 1])? {
                break;
            }
            i += 1;
            n += 1;
        }
        Ok((n, false))
    }
}

fn binarysort(a: &mut [JV], lo: usize, hi: usize, mut start: usize, lt: &mut Lt) -> JResult<()> {
    if start == lo {
        start += 1;
    }
    while start < hi {
        let pivot = a[start].clone();
        let mut l = lo;
        let mut r = start;
        while l < r {
            let p = l + ((r - l) >> 1);
            if lt(&pivot, &a[p])? {
                r = p;
            } else {
                l = p + 1;
            }
        }
        let mut p = start;
        while p > l {
            a[p] = a[p - 1].clone();
            p -= 1;
        }
        a[l] = pivot;
        start += 1;
    }
    Ok(())
}

/// Leftmost insertion point of `key` in `a[base..base+n]` (`gallop_left`).
fn gallop_left(
    key: &JV,
    a: &[JV],
    base: usize,
    n: usize,
    hint: usize,
    lt: &mut Lt,
) -> JResult<usize> {
    let mut lastofs: isize = 0;
    let mut ofs: isize = 1;
    let hint_i = hint as isize;
    let n_i = n as isize;
    if lt(&a[base + hint], key)? {
        let maxofs = n_i - hint_i;
        while ofs < maxofs {
            if lt(&a[base + hint + ofs as usize], key)? {
                lastofs = ofs;
                ofs = (ofs << 1) + 1;
            } else {
                break;
            }
        }
        if ofs > maxofs {
            ofs = maxofs;
        }
        lastofs += hint_i;
        ofs += hint_i;
    } else {
        let maxofs = hint_i + 1;
        while ofs < maxofs {
            if lt(&a[base + hint - ofs as usize], key)? {
                break;
            }
            lastofs = ofs;
            ofs = (ofs << 1) + 1;
        }
        if ofs > maxofs {
            ofs = maxofs;
        }
        let k = lastofs;
        lastofs = hint_i - ofs;
        ofs = hint_i - k;
    }
    lastofs += 1;
    while lastofs < ofs {
        let m = lastofs + ((ofs - lastofs) >> 1);
        if lt(&a[base + m as usize], key)? {
            lastofs = m + 1;
        } else {
            ofs = m;
        }
    }
    Ok(ofs as usize)
}

/// Rightmost insertion point of `key` in `a[base..base+n]` (`gallop_right`).
fn gallop_right(
    key: &JV,
    a: &[JV],
    base: usize,
    n: usize,
    hint: usize,
    lt: &mut Lt,
) -> JResult<usize> {
    let mut lastofs: isize = 0;
    let mut ofs: isize = 1;
    let hint_i = hint as isize;
    let n_i = n as isize;
    if lt(key, &a[base + hint])? {
        let maxofs = hint_i + 1;
        while ofs < maxofs {
            if lt(key, &a[base + hint - ofs as usize])? {
                lastofs = ofs;
                ofs = (ofs << 1) + 1;
            } else {
                break;
            }
        }
        if ofs > maxofs {
            ofs = maxofs;
        }
        let k = lastofs;
        lastofs = hint_i - ofs;
        ofs = hint_i - k;
    } else {
        let maxofs = n_i - hint_i;
        while ofs < maxofs {
            if lt(key, &a[base + hint + ofs as usize])? {
                break;
            }
            lastofs = ofs;
            ofs = (ofs << 1) + 1;
        }
        if ofs > maxofs {
            ofs = maxofs;
        }
        lastofs += hint_i;
        ofs += hint_i;
    }
    lastofs += 1;
    while lastofs < ofs {
        let m = lastofs + ((ofs - lastofs) >> 1);
        if lt(key, &a[base + m as usize])? {
            ofs = m;
        } else {
            lastofs = m + 1;
        }
    }
    Ok(ofs as usize)
}

fn merge_lo(
    ms: &mut MergeState,
    a: &mut [JV],
    pa0: usize,
    mut na: usize,
    pb0: usize,
    mut nb: usize,
    lt: &mut Lt,
) -> JResult<()> {
    let tmp: Vec<JV> = a[pa0..pa0 + na].to_vec();
    let mut dest = pa0;
    let mut pa = 0usize; // index into tmp
    let mut pb = pb0;
    let mut min_gallop = ms.min_gallop;

    a[dest] = a[pb].clone();
    dest += 1;
    pb += 1;
    nb -= 1;
    let result: JResult<()> = (|| {
        if nb == 0 {
            return Ok(());
        }
        if na == 1 {
            return Err(JErr::code("__copyb__", 0));
        }
        loop {
            let mut acount = 0usize;
            let mut bcount = 0usize;
            loop {
                if lt(&a[pb], &tmp[pa])? {
                    a[dest] = a[pb].clone();
                    dest += 1;
                    pb += 1;
                    bcount += 1;
                    acount = 0;
                    nb -= 1;
                    if nb == 0 {
                        return Ok(());
                    }
                    if bcount >= min_gallop {
                        break;
                    }
                } else {
                    a[dest] = tmp[pa].clone();
                    dest += 1;
                    pa += 1;
                    acount += 1;
                    bcount = 0;
                    na -= 1;
                    if na == 1 {
                        return Err(JErr::code("__copyb__", 0));
                    }
                    if acount >= min_gallop {
                        break;
                    }
                }
            }
            min_gallop += 1;
            loop {
                min_gallop -= usize::from(min_gallop > 1);
                ms.min_gallop = min_gallop;
                let k = gallop_right(&a[pb].clone(), &tmp, pa, na, 0, lt)?;
                acount = k;
                if k > 0 {
                    for _ in 0..k {
                        a[dest] = tmp[pa].clone();
                        dest += 1;
                        pa += 1;
                    }
                    na -= k;
                    if na == 1 {
                        return Err(JErr::code("__copyb__", 0));
                    }
                    if na == 0 {
                        return Ok(());
                    }
                }
                a[dest] = a[pb].clone();
                dest += 1;
                pb += 1;
                nb -= 1;
                if nb == 0 {
                    return Ok(());
                }
                let key = tmp[pa].clone();
                let k = gallop_left(&key, a, pb, nb, 0, lt)?;
                bcount = k;
                if k > 0 {
                    for _ in 0..k {
                        a[dest] = a[pb].clone();
                        dest += 1;
                        pb += 1;
                    }
                    nb -= k;
                    if nb == 0 {
                        return Ok(());
                    }
                }
                a[dest] = tmp[pa].clone();
                dest += 1;
                pa += 1;
                na -= 1;
                if na == 1 {
                    return Err(JErr::code("__copyb__", 0));
                }
                if acount < MIN_GALLOP && bcount < MIN_GALLOP {
                    break;
                }
            }
            min_gallop += 1;
            ms.min_gallop = min_gallop;
        }
    })();
    match result {
        Ok(()) => {
            // Succeed: copy what remains of a.
            a[dest..dest + na].clone_from_slice(&tmp[pa..pa + na]);
            Ok(())
        }
        Err(e) if e.code == "__copyb__" => {
            for i in 0..nb {
                a[dest + i] = a[pb + i].clone();
            }
            a[dest + nb] = tmp[pa].clone();
            Ok(())
        }
        Err(e) => {
            // Restore the remaining elements (CPython leaves a permutation; the result is discarded).
            a[dest..dest + na].clone_from_slice(&tmp[pa..pa + na]);
            Err(e)
        }
    }
}

fn merge_hi(
    ms: &mut MergeState,
    a: &mut [JV],
    pa0: usize,
    mut na: usize,
    pb0: usize,
    mut nb: usize,
    lt: &mut Lt,
) -> JResult<()> {
    let tmp: Vec<JV> = a[pb0..pb0 + nb].to_vec();
    // Positions are tracked as "one past" to stay non-negative.
    let mut dest = pb0 + nb; // dest points one past the slot to write
    let mut pa = pa0 + na; // one past current a element
    let mut pb = nb; // one past current tmp element
    let basea = pa0;
    let mut min_gallop = ms.min_gallop;

    a[dest - 1] = a[pa - 1].clone();
    dest -= 1;
    pa -= 1;
    na -= 1;
    let result: JResult<()> = (|| {
        if na == 0 {
            return Ok(());
        }
        if nb == 1 {
            return Err(JErr::code("__copya__", 0));
        }
        loop {
            let mut acount = 0usize;
            let mut bcount = 0usize;
            loop {
                if lt(&tmp[pb - 1], &a[pa - 1])? {
                    a[dest - 1] = a[pa - 1].clone();
                    dest -= 1;
                    pa -= 1;
                    acount += 1;
                    bcount = 0;
                    na -= 1;
                    if na == 0 {
                        return Ok(());
                    }
                    if acount >= min_gallop {
                        break;
                    }
                } else {
                    a[dest - 1] = tmp[pb - 1].clone();
                    dest -= 1;
                    pb -= 1;
                    bcount += 1;
                    acount = 0;
                    nb -= 1;
                    if nb == 1 {
                        return Err(JErr::code("__copya__", 0));
                    }
                    if bcount >= min_gallop {
                        break;
                    }
                }
            }
            min_gallop += 1;
            loop {
                min_gallop -= usize::from(min_gallop > 1);
                ms.min_gallop = min_gallop;
                let key = tmp[pb - 1].clone();
                let k = gallop_right(&key, a, basea, na, na - 1, lt)?;
                let k = na - k;
                acount = k;
                if k > 0 {
                    for _ in 0..k {
                        a[dest - 1] = a[pa - 1].clone();
                        dest -= 1;
                        pa -= 1;
                    }
                    na -= k;
                    if na == 0 {
                        return Ok(());
                    }
                }
                a[dest - 1] = tmp[pb - 1].clone();
                dest -= 1;
                pb -= 1;
                nb -= 1;
                if nb == 1 {
                    return Err(JErr::code("__copya__", 0));
                }
                let key = a[pa - 1].clone();
                let k = gallop_left(&key, &tmp, 0, nb, nb - 1, lt)?;
                let k = nb - k;
                bcount = k;
                if k > 0 {
                    for _ in 0..k {
                        a[dest - 1] = tmp[pb - 1].clone();
                        dest -= 1;
                        pb -= 1;
                    }
                    nb -= k;
                    if nb == 1 {
                        return Err(JErr::code("__copya__", 0));
                    }
                    if nb == 0 {
                        return Ok(());
                    }
                }
                a[dest - 1] = a[pa - 1].clone();
                dest -= 1;
                pa -= 1;
                na -= 1;
                if na == 0 {
                    return Ok(());
                }
                if acount < MIN_GALLOP && bcount < MIN_GALLOP {
                    break;
                }
            }
            min_gallop += 1;
            ms.min_gallop = min_gallop;
        }
    })();
    match result {
        Ok(()) => {
            for i in 0..nb {
                a[dest - nb + i] = tmp[i].clone();
            }
            Ok(())
        }
        Err(e) if e.code == "__copya__" => {
            // Move the remaining na elements of a up, then put the single b first.
            for _ in 0..na {
                a[dest - 1] = a[pa - 1].clone();
                dest -= 1;
                pa -= 1;
            }
            a[dest - 1] = tmp[0].clone();
            Ok(())
        }
        Err(e) => {
            for i in 0..nb {
                a[dest - nb + i] = tmp[i].clone();
            }
            Err(e)
        }
    }
}

fn merge_at(ms: &mut MergeState, a: &mut [JV], i: usize, lt: &mut Lt) -> JResult<()> {
    let mut pa = ms.pending[i].base;
    let mut na = ms.pending[i].len;
    let pb = ms.pending[i + 1].base;
    let mut nb = ms.pending[i + 1].len;
    ms.pending[i].len = na + nb;
    ms.pending.remove(i + 1);

    let key = a[pb].clone();
    let k = gallop_right(&key, a, pa, na, 0, lt)?;
    pa += k;
    na -= k;
    if na == 0 {
        return Ok(());
    }
    let key = a[pa + na - 1].clone();
    nb = gallop_left(&key, a, pb, nb, nb - 1, lt)?;
    if nb == 0 {
        return Ok(());
    }
    if na <= nb {
        merge_lo(ms, a, pa, na, pb, nb, lt)
    } else {
        merge_hi(ms, a, pa, na, pb, nb, lt)
    }
}

fn powerloop(s1: usize, n1: usize, n2: usize, n: usize) -> i32 {
    let mut result = 0;
    let mut a = 2 * s1 + n1;
    let mut b = a + n1 + n2;
    loop {
        result += 1;
        if a >= n {
            a -= n;
            b -= n;
        } else if b >= n {
            break;
        }
        a <<= 1;
        b <<= 1;
    }
    result
}

fn found_new_run(ms: &mut MergeState, a: &mut [JV], n2: usize, lt: &mut Lt) -> JResult<()> {
    if let Some(last) = ms.pending.last() {
        let power = powerloop(last.base, last.len, n2, ms.listlen);
        while ms.pending.len() > 1 && ms.pending[ms.pending.len() - 2].power > power {
            let i = ms.pending.len() - 2;
            merge_at(ms, a, i, lt)?;
        }
        if let Some(last) = ms.pending.last_mut() {
            last.power = power;
        }
    }
    Ok(())
}

fn merge_force_collapse(ms: &mut MergeState, a: &mut [JV], lt: &mut Lt) -> JResult<()> {
    while ms.pending.len() > 1 {
        let mut n = ms.pending.len() - 2;
        if n > 0 && ms.pending[n - 1].len < ms.pending[n + 1].len {
            n -= 1;
        }
        merge_at(ms, a, n, lt)?;
    }
    Ok(())
}

/// CPython 3.12 `list.sort()` with `lt` as the `<` operation.
pub(crate) fn listsort(a: &mut [JV], lt: &mut Lt) -> JResult<()> {
    let n = a.len();
    if n < 2 {
        return Ok(());
    }
    let mut ms = MergeState {
        min_gallop: MIN_GALLOP,
        pending: Vec::new(),
        listlen: n,
    };
    let minrun = compute_minrun(n);
    let mut lo = 0;
    let mut nremaining = n;
    while nremaining > 0 {
        let (mut run, descending) = count_run(a, lo, lo + nremaining, lt)?;
        if descending {
            a[lo..lo + run].reverse();
        }
        if run < minrun {
            let force = nremaining.min(minrun);
            binarysort(a, lo, lo + force, lo + run, lt)?;
            run = force;
        }
        found_new_run(&mut ms, a, run, lt)?;
        ms.pending.push(Run {
            base: lo,
            len: run,
            power: 0,
        });
        lo += run;
        nremaining -= run;
    }
    merge_force_collapse(&mut ms, a, lt)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ints(v: &[i64]) -> Vec<JV> {
        v.iter().map(|&i| JV::Int(i)).collect()
    }

    fn as_ints(v: &[JV]) -> Vec<i64> {
        v.iter()
            .map(|x| match x {
                JV::Int(i) => *i,
                _ => -1,
            })
            .collect()
    }

    #[test]
    fn sorts_large_inputs() {
        let mut seed = 12345u64;
        let mut data = Vec::new();
        for _ in 0..2000 {
            seed = seed.wrapping_mul(6_364_136_223_846_793_005).wrapping_add(1);
            data.push((seed >> 33) as i64 % 500);
        }
        let mut v = ints(&data);
        listsort(&mut v, &mut |a, b| py_lt(a, b)).unwrap();
        let mut expected = data.clone();
        expected.sort();
        assert_eq!(as_ints(&v), expected);
    }

    #[test]
    fn small_inputs() {
        let mut v = ints(&[3, 1, 2]);
        listsort(&mut v, &mut |a, b| py_lt(a, b)).unwrap();
        assert_eq!(as_ints(&v), vec![1, 2, 3]);
    }
}
