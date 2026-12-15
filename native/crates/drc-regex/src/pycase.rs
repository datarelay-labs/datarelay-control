//! CPython `sre` case semantics and code point sets.
//!
//! Python `re` (str patterns) decides case-insensitive equality with the simple
//! lowercase mapping (`_sre.unicode_tolower`), the special-case table
//! `re._casefix._EXTRA_CASES`, and, for some character-set ranges, the
//! uppercase mapping `Py_UNICODE_TOUPPER`. The data comes from [`crate::pycase_tables`], generated
//! from CPython 3.12 by `tools/gen_pycase_tables.py`.

use std::collections::HashMap;
use std::sync::OnceLock;

use crate::pycase_tables::{EXTRA_CASES, LOWER, UPPER};

/// Largest Unicode scalar value.
pub(crate) const MAX_CP: u32 = 0x10_FFFF;

fn lookup(table: &[(u32, u32)], c: u32) -> u32 {
    table
        .binary_search_by_key(&c, |&(k, _)| k)
        .map_or(c, |i| table[i].1)
}

/// `_sre.unicode_tolower`.
pub(crate) fn lower(c: u32) -> u32 {
    lookup(LOWER, c)
}

/// `sre_upper_unicode` (`Py_UNICODE_TOUPPER`: the simple uppercase mapping, or
/// the first character of the full mapping for special-cased characters, so
/// `upper('ß') == 'S'`).
pub(crate) fn upper(c: u32) -> u32 {
    lookup(UPPER, c)
}

/// `_sre.unicode_iscased`.
pub(crate) fn is_cased(c: u32) -> bool {
    lower(c) != c || upper(c) != c
}

/// `_EXTRA_CASES.get(lo, ())`.
pub(crate) fn extra_cases(lo: u32) -> &'static [u32] {
    EXTRA_CASES
        .binary_search_by_key(&lo, |&(k, _)| k)
        .map_or(&[], |i| EXTRA_CASES[i].1)
}

/// `_sre.ascii_tolower`.
pub(crate) fn ascii_lower(c: u32) -> u32 {
    if (u32::from(b'A')..=u32::from(b'Z')).contains(&c) {
        c + 32
    } else {
        c
    }
}

/// `_sre.ascii_iscased`.
pub(crate) fn ascii_is_cased(c: u32) -> bool {
    c < 128 && (c as u8).is_ascii_alphabetic()
}

/// Every code point whose lowercase is `lo` (`lo` itself included when it is
/// its own lowercase).
pub(crate) fn lower_preimage_of(lo: u32) -> Vec<u32> {
    static INVERSE: OnceLock<HashMap<u32, Vec<u32>>> = OnceLock::new();
    let inverse = INVERSE.get_or_init(|| {
        let mut map: HashMap<u32, Vec<u32>> = HashMap::new();
        for &(c, l) in LOWER {
            map.entry(l).or_default().push(c);
        }
        map
    });
    let mut out = inverse.get(&lo).cloned().unwrap_or_default();
    if lower(lo) == lo {
        out.push(lo);
    }
    out.sort_unstable();
    out
}

/// A set of code points as sorted, disjoint, non-adjacent inclusive ranges.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct CpSet {
    ranges: Vec<(u32, u32)>,
}

impl CpSet {
    pub(crate) fn new() -> Self {
        Self::default()
    }

    pub(crate) fn from_ranges(mut ranges: Vec<(u32, u32)>) -> Self {
        ranges.sort_unstable();
        let mut merged: Vec<(u32, u32)> = Vec::with_capacity(ranges.len());
        for (lo, hi) in ranges {
            match merged.last_mut() {
                Some(last) if lo <= last.1.saturating_add(1) => last.1 = last.1.max(hi),
                _ => merged.push((lo, hi)),
            }
        }
        Self { ranges: merged }
    }

    pub(crate) fn single(c: u32) -> Self {
        Self {
            ranges: vec![(c, c)],
        }
    }

    pub(crate) fn ranges(&self) -> &[(u32, u32)] {
        &self.ranges
    }

    pub(crate) fn is_empty(&self) -> bool {
        self.ranges.is_empty()
    }

    pub(crate) fn contains(&self, c: u32) -> bool {
        let i = self.ranges.partition_point(|&(_, hi)| hi < c);
        self.ranges.get(i).is_some_and(|&(lo, _)| lo <= c)
    }

    pub(crate) fn union(&self, other: &Self) -> Self {
        let mut all = self.ranges.clone();
        all.extend_from_slice(&other.ranges);
        Self::from_ranges(all)
    }

    pub(crate) fn complement(&self) -> Self {
        let mut out = Vec::with_capacity(self.ranges.len() + 1);
        let mut next = 0u32;
        for &(lo, hi) in &self.ranges {
            if lo > next {
                out.push((next, lo - 1));
            }
            next = hi.saturating_add(1);
        }
        if next <= MAX_CP && self.ranges.last().is_none_or(|&(_, hi)| hi < MAX_CP) {
            out.push((next, MAX_CP));
        }
        Self { ranges: out }
    }

    pub(crate) fn difference(&self, other: &Self) -> Self {
        self.intersection(&other.complement())
    }

    pub(crate) fn intersection(&self, other: &Self) -> Self {
        let (mut i, mut j) = (0, 0);
        let mut out = Vec::new();
        while i < self.ranges.len() && j < other.ranges.len() {
            let (a0, a1) = self.ranges[i];
            let (b0, b1) = other.ranges[j];
            let lo = a0.max(b0);
            let hi = a1.min(b1);
            if lo <= hi {
                out.push((lo, hi));
            }
            if a1 < b1 {
                i += 1;
            } else {
                j += 1;
            }
        }
        Self { ranges: out }
    }
}

fn domain(table: &'static [(u32, u32)], cell: &'static OnceLock<CpSet>) -> &'static CpSet {
    cell.get_or_init(|| CpSet::from_ranges(table.iter().map(|&(c, _)| (c, c)).collect()))
}

/// `{c : lower(c) ∈ targets}`.
pub(crate) fn lower_preimage(targets: &CpSet) -> CpSet {
    static DOMAIN: OnceLock<CpSet> = OnceLock::new();
    let changed = domain(LOWER, &DOMAIN);
    let mut ranges = targets.difference(changed).ranges;
    ranges.extend(
        LOWER
            .iter()
            .filter(|&&(_, l)| targets.contains(l))
            .map(|&(c, _)| (c, c)),
    );
    CpSet::from_ranges(ranges)
}

/// `{c : ascii_lower(c) ∈ targets}`.
pub(crate) fn ascii_lower_preimage(targets: &CpSet) -> CpSet {
    let upper_ascii = CpSet::from_ranges(vec![(u32::from(b'A'), u32::from(b'Z'))]);
    let mut ranges = targets.difference(&upper_ascii).ranges;
    ranges.extend(
        (u32::from(b'A')..=u32::from(b'Z'))
            .filter(|&c| targets.contains(c + 32))
            .map(|c| (c, c)),
    );
    CpSet::from_ranges(ranges)
}

/// `{x : upper(x) ∈ [lo, hi]}` restricted to code points whose uppercase differs.
pub(crate) fn upper_preimage_of_range(lo: u32, hi: u32) -> CpSet {
    CpSet::from_ranges(
        UPPER
            .iter()
            .filter(|&&(_, u)| lo <= u && u <= hi)
            .map(|&(c, _)| (c, c))
            .collect(),
    )
}

/// `{lower(i) : i ∈ [lo, hi]}` for a range inside the BMP.
pub(crate) fn lower_image_of_range(lo: u32, hi: u32) -> CpSet {
    static DOMAIN: OnceLock<CpSet> = OnceLock::new();
    let changed = domain(LOWER, &DOMAIN);
    let range = CpSet::from_ranges(vec![(lo, hi)]);
    let mut ranges = range.difference(changed).ranges;
    let start = LOWER.partition_point(|&(c, _)| c < lo);
    ranges.extend(
        LOWER[start..]
            .iter()
            .take_while(|&&(c, _)| c <= hi)
            .map(|&(_, l)| (l, l)),
    );
    CpSet::from_ranges(ranges)
}

/// `{ascii_lower(i) : i ∈ [lo, hi]}`.
pub(crate) fn ascii_lower_image_of_range(lo: u32, hi: u32) -> CpSet {
    let range = CpSet::from_ranges(vec![(lo, hi)]);
    let upper_ascii = CpSet::from_ranges(vec![(u32::from(b'A'), u32::from(b'Z'))]);
    let mut ranges = range.difference(&upper_ascii).ranges;
    let overlap = range.intersection(&upper_ascii);
    ranges.extend(overlap.ranges().iter().map(|&(a, b)| (a + 32, b + 32)));
    CpSet::from_ranges(ranges)
}

/// Whether any code point in `[lo, hi]` is cased (`any(map(iscased, r))`).
pub(crate) fn range_has_cased(lo: u32, hi: u32) -> bool {
    let start = LOWER.partition_point(|&(c, _)| c < lo);
    if LOWER.get(start).is_some_and(|&(c, _)| c <= hi) {
        return true;
    }
    let start = UPPER.partition_point(|&(c, _)| c < lo);
    UPPER.get(start).is_some_and(|&(c, _)| c <= hi)
}

/// Whether any code point in `[lo, hi]` is an ASCII letter.
pub(crate) fn range_has_ascii_cased(lo: u32, hi: u32) -> bool {
    let range = CpSet::from_ranges(vec![(lo, hi)]);
    let letters = CpSet::from_ranges(vec![
        (u32::from(b'A'), u32::from(b'Z')),
        (u32::from(b'a'), u32::from(b'z')),
    ]);
    !range.intersection(&letters).is_empty()
}

/// Character categories (`\d`, `\s`, `\w` and their negations).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub(crate) enum Category {
    Digit,
    NotDigit,
    Space,
    NotSpace,
    Word,
    NotWord,
}

impl Category {
    pub(crate) fn from_escape(c: char) -> Option<Self> {
        Some(match c {
            'd' => Self::Digit,
            'D' => Self::NotDigit,
            's' => Self::Space,
            'S' => Self::NotSpace,
            'w' => Self::Word,
            'W' => Self::NotWord,
            _ => return None,
        })
    }

    /// Code points in the category. Unicode categories use the data plane's
    /// existing definitions (the `regex` crate's Perl classes, as without
    /// IGNORECASE); ASCII categories are CPython's `SRE_IS_*` ASCII tests.
    pub(crate) fn set(self, ascii: bool) -> CpSet {
        let (base, negated) = match self {
            Self::Digit => (0, false),
            Self::NotDigit => (0, true),
            Self::Space => (1, false),
            Self::NotSpace => (1, true),
            Self::Word => (2, false),
            Self::NotWord => (2, true),
        };
        let set = if ascii {
            ascii_category(base)
        } else {
            unicode_category(base)
        };
        if negated {
            set.complement()
        } else {
            set.clone()
        }
    }
}

fn ascii_category(base: usize) -> &'static CpSet {
    static SETS: OnceLock<[CpSet; 3]> = OnceLock::new();
    &SETS.get_or_init(|| {
        let b = |c: u8| u32::from(c);
        [
            CpSet::from_ranges(vec![(b(b'0'), b(b'9'))]),
            CpSet::from_ranges(vec![(0x09, 0x0D), (0x20, 0x20)]),
            CpSet::from_ranges(vec![
                (b(b'0'), b(b'9')),
                (b(b'A'), b(b'Z')),
                (b(b'_'), b(b'_')),
                (b(b'a'), b(b'z')),
            ]),
        ]
    })[base]
}

fn unicode_category(base: usize) -> &'static CpSet {
    static SETS: OnceLock<[CpSet; 3]> = OnceLock::new();
    &SETS.get_or_init(|| [perl_class(r"\d"), perl_class(r"\s"), perl_class(r"\w")])[base]
}

fn perl_class(pattern: &str) -> CpSet {
    use regex_syntax::hir::{Class, HirKind};
    let hir = regex_syntax::Parser::new()
        .parse(pattern)
        .expect("Perl class parses");
    match hir.kind() {
        HirKind::Class(Class::Unicode(class)) => CpSet::from_ranges(
            class
                .iter()
                .map(|r| (u32::from(r.start()), u32::from(r.end())))
                .collect(),
        ),
        other => unreachable!("unexpected HIR for {pattern}: {other:?}"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pycase_tables::UNICODE_VERSION;

    #[test]
    fn tables_are_sorted_and_consistent() {
        assert_eq!(UNICODE_VERSION, "15.0.0");
        assert!(LOWER.windows(2).all(|w| w[0].0 < w[1].0));
        assert!(UPPER.windows(2).all(|w| w[0].0 < w[1].0));
        assert!(EXTRA_CASES.windows(2).all(|w| w[0].0 < w[1].0));
        // Lowering never crosses the BMP boundary (the charset emulation relies on it).
        assert!(LOWER.iter().all(|&(c, l)| (c < 0x1_0000) == (l < 0x1_0000)));
    }

    #[test]
    fn known_mappings() {
        assert_eq!(lower(0x130), u32::from('i')); // İ
        assert_eq!(lower(0x212A), u32::from('k')); // Kelvin sign
        assert_eq!(lower(0x17F), 0x17F); // ſ lowercases to itself
        assert_eq!(upper(0x17F), u32::from('S'));
        assert!(is_cased(0x17F));
        assert!(is_cased(u32::from('ß'))); // upper(ß) is 'S' (first of "SS")
        assert_eq!(extra_cases(u32::from('s')), &[0x17F]);
        assert_eq!(lower_preimage_of(u32::from('k')), [0x4B, 0x6B, 0x212A]);
        assert_eq!(lower_preimage_of(0x17F), [0x17F]);
        assert_eq!(lower_preimage_of(0x3C2), [0x3C2]);
        assert!(is_cased(0x390)); // CPython: first character of the full uppercase
    }

    #[test]
    fn set_algebra() {
        let a = CpSet::from_ranges(vec![(5, 10), (11, 12), (20, 20)]);
        assert_eq!(a.ranges(), &[(5, 12), (20, 20)]);
        let c = a.complement();
        assert_eq!(c.ranges(), &[(0, 4), (13, 19), (21, MAX_CP)]);
        assert_eq!(c.complement(), a);
        assert!(a.contains(12) && !a.contains(13) && a.contains(20));
        let b = CpSet::from_ranges(vec![(8, 30)]);
        assert_eq!(a.intersection(&b).ranges(), &[(8, 12), (20, 20)]);
        assert_eq!(a.difference(&b).ranges(), &[(5, 7)]);
        assert_eq!(CpSet::new().complement().ranges(), &[(0, MAX_CP)]);
        assert!(
            CpSet::from_ranges(vec![(0, MAX_CP)])
                .complement()
                .is_empty()
        );
    }
}
