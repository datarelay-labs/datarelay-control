"""Differential parity: data-plane regex IGNORECASE/ASCII semantics vs CPython ``re``.

The oracle is the running interpreter's ``re`` module (CPython 3.12, the semantics
the product exposed before the data plane moved to Rust), with one documented,
version-aware exception (see ``_oracle_compile``): case-insensitive character sets
with items outside the BMP follow the corrected ``_optimize_charset`` of CPython
3.12.8+ and 3.13.1+ (gh-126505), on every 3.12 release. The native side is
``app.runtime.dataplane.regex_search`` (``drc-regex`` through ``drc-py``).

The corpus is every code point (BMP and beyond, surrogates excluded) that ``sre``
treats as cased, has a different case fold, or appears in ``re._casefix``, plus a
few uncased characters. Each pattern is run with a ``search(text, pos)`` loop over
the whole corpus string, so a pattern of the form ``X+`` (``X`` one character
literal or set) compares membership of every corpus character in ``X``.

Known, pre-existing differences that are not about case (``\\w``/``\\s`` membership
of some characters, ``\\B`` on an empty string) are kept out of the corpus for the
patterns they would affect and documented where they are filtered.
"""

from __future__ import annotations

import contextlib
import functools
import inspect
import random
import re
import sys
from collections.abc import Iterator
from re import _compiler, _parser
from re._casefix import _EXTRA_CASES

import _sre
import pytest

from app.runtime.dataplane import regex_search

pytestmark = pytest.mark.skipif(
    sys.version_info[:2] != (3, 12), reason="parity oracle is CPython 3.12's re"
)

_FLAG_BITS = {"ignore_case": re.IGNORECASE, "multiline": re.MULTILINE, "dot_all": re.DOTALL, "verbose": re.VERBOSE}


# ---------------------------------------------------------------------------
# Oracle: CPython ``re`` with the gh-126505 character-set fix.
#
# CPython 3.12.8 and 3.13.1 (gh-126505, python/cpython#126557, Nov 2024) fixed
# ``re._compiler._optimize_charset`` for case-insensitive character sets with
# items outside the BMP:
#
# * a non-BMP literal is lowered like any other literal before it is stored
#   (3.12.0-3.12.7 stored the original, so with IN_UNI_IGNORE an upper-case
#   non-BMP literal in a multi-item set never matched, e.g. ``[\U00010400x]``
#   did not match U+10400), and ``hascased`` follows the lowered literal;
# * with the ASCII flag, a range reaching beyond the BMP stays a plain RANGE
#   (3.12.0-3.12.7 made it RANGE_UNI_IGNORE, which tests the Unicode upper case).
#
# That function is the only ``re``/``_sre`` difference between Ubuntu 24.04's
# CPython 3.12.3 and the latest 3.12.x of ``python:3.12-bookworm`` that these
# tests exercise; the case tables are identical. The data plane implements the
# corrected semantics on every runtime. Where the live ``re`` already has the
# fix it is the oracle as is. On an older 3.12 the oracle applies the upstream
# change to that interpreter's own ``_optimize_charset`` and uses the result only
# for patterns whose compiled code it changes; every other pattern is compiled by
# the live ``re`` unchanged. ``test_oracle_follows_gh126505`` pins the expected
# results independently of the interpreter.
# ---------------------------------------------------------------------------

# (3.12.0-3.12.7 text, 3.12.8+ semantics); the comment-only upstream changes are
# left out.
_GH126505_HUNKS = (
    (
        "                        lo = fixup(av)\n"
        "                        charmap[lo] = 1\n"
        "                        if fixes and lo in fixes:\n"
        "                            for k in fixes[lo]:\n",
        "                        av = fixup(av)\n"
        "                        charmap[av] = 1\n"
        "                        if fixes and av in fixes:\n"
        "                            for k in fixes[av]:\n",
    ),
    (
        "                if fixup:\n"
        "                    hascased = True\n",
        "                if fixup:\n",
    ),
    (
        "                    if op is RANGE:\n"
        "                        op = RANGE_UNI_IGNORE\n",
        "                    if op is RANGE:\n"
        "                        if fixes:\n"
        "                            op = RANGE_UNI_IGNORE\n"
        "                        hascased = True\n"
        "                    else:\n"
        "                        assert op is LITERAL\n"
        "                        if not hascased and iscased(av):\n"
        "                            hascased = True\n",
    ),
)


def _live_re_has_gh126505() -> bool:
    unicode_fixed = re.fullmatch("[\U00010400x]", "\U00010400", re.IGNORECASE) is not None
    ascii_fixed = re.fullmatch("[\ua7aa-\U00010000]", "\u0266", re.IGNORECASE | re.ASCII) is None
    assert unicode_fixed == ascii_fixed, "re has only part of the gh-126505 fix"
    return unicode_fixed


LIVE_RE_HAS_GH126505 = _live_re_has_gh126505()


@functools.cache
def _gh126505_optimize_charset():
    source = inspect.getsource(_compiler._optimize_charset)
    for old, new in _GH126505_HUNKS:
        assert source.count(old) == 1, f"unexpected _optimize_charset source: {old!r}"
        source = source.replace(old, new)
    namespace = dict(vars(_compiler))
    exec(compile(source, "<_optimize_charset with gh-126505>", "exec"), namespace)
    return namespace["_optimize_charset"]


@contextlib.contextmanager
def _gh126505_compiler() -> Iterator[None]:
    stock = _compiler._optimize_charset
    _compiler._optimize_charset = _gh126505_optimize_charset()
    try:
        yield
    finally:
        _compiler._optimize_charset = stock


def _oracle_compile(pattern: str, bits: int) -> re.Pattern[str]:
    compiled = re.compile(pattern, bits)
    if LIVE_RE_HAS_GH126505:
        return compiled
    stock_code = _compiler._code(_parser.parse(pattern, bits), bits)
    with _gh126505_compiler():
        fixed_code = _compiler._code(_parser.parse(pattern, bits), bits)
        if fixed_code == stock_code:
            return compiled
        return _compiler.compile(pattern, bits)


def _corpus() -> list[str]:
    extra = set(_EXTRA_CASES)
    for values in _EXTRA_CASES.values():
        extra.update(values)
    chars = []
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        ch = chr(cp)
        if _sre.unicode_iscased(cp) or cp in extra or ch.casefold() != ch:
            chars.append(ch)
    chars += list("0123456789_- \t\n#.%~") + ["\u00a0", "\u2028", "\u0660", "\U0001f600"]
    return chars


CORPUS = _corpus()
TEXT = "".join(CORPUS)


def _python_spans(pattern: str, text: str, flags: dict[str, bool]) -> object:
    bits = 0
    for name, on in flags.items():
        if on:
            bits |= _FLAG_BITS[name]
    try:
        compiled = _oracle_compile(pattern, bits)
    except (re.error, ValueError):
        return "error"
    out = []
    pos = 0
    while pos <= len(text):
        m = compiled.search(text, pos)
        if m is None:
            break
        out.append(tuple(m.span(g) if m.start(g) != -1 else None for g in range(compiled.groups + 1)))
        pos = m.end() if m.end() > m.start() else m.end() + 1
    return out


def _native_spans(pattern: str, text: str, flags: dict[str, bool]) -> object:
    out = []
    pos = 0
    while pos <= len(text):
        try:
            spans = regex_search(pattern, text, pos=pos, **flags)
        except ValueError:
            return "error"
        if spans is None:
            break
        out.append(tuple(tuple(s) if s is not None else None for s in spans))
        start, end = spans[0]
        pos = end if end > start else end + 1
    return out


def _diff(cases: list[tuple[str, str, dict[str, bool]]]) -> list[str]:
    problems = []
    for pattern, text, flags in cases:
        expected = _python_spans(pattern, text, flags)
        actual = _native_spans(pattern, text, flags)
        if expected != actual:
            detail = _first_difference(expected, actual)
            problems.append(f"{pattern!r} {flags}: {detail}")
    return problems


def _first_difference(expected: object, actual: object) -> str:
    if isinstance(expected, str) or isinstance(actual, str):
        return f"python={expected!r} native={actual!r}"
    exp_set, act_set = set(expected), set(actual)
    only_py = sorted(exp_set - act_set)[:3]
    only_native = sorted(act_set - exp_set)[:3]
    return f"only python={only_py} only native={only_native}"


def _esc(ch: str) -> str:
    return re.escape(ch)


IC = {"ignore_case": True}
PLAIN: dict[str, bool] = {}


def _assert_no_differences(cases: list[tuple[str, str, dict[str, bool]]]) -> None:
    problems = _diff(cases)
    assert not problems, f"{len(problems)} of {len(cases)} patterns differ:\n" + "\n".join(problems[:25])


def test_corpus_covers_cased_code_points() -> None:
    bmp = [c for c in CORPUS if ord(c) <= 0xFFFF]
    assert len(bmp) > 2400
    assert len(CORPUS) > len(bmp) + 200


def test_ignorecase_literals_match_python() -> None:
    cases = []
    for ch in CORPUS:
        cases.append((_esc(ch) + "+", TEXT, IC))
        cases.append(("[^" + _esc(ch) + "]+", TEXT, IC))
        # A two-item set goes through IN_UNI_IGNORE instead of LITERAL_UNI_IGNORE.
        cases.append(("[" + _esc(ch) + "\\x00]+", TEXT, IC))
    _assert_no_differences(cases)


def test_ignorecase_ranges_match_python() -> None:
    rng = random.Random(20261212)
    fixed = [
        ("A", "Z"), ("a", "z"), ("\u00c0", "\u00de"), ("\u00e0", "\u00ff"), ("\u0100", "\u017f"),
        ("\u0370", "\u03ff"), ("\u0400", "\u04ff"), ("\u10a0", "\u10ff"), ("\u13a0", "\u13ff"),
        ("\u1e00", "\u1fff"), ("\u2160", "\u2188"), ("\u24b6", "\u24e9"), ("\uff21", "\uff3a"),
        ("\U00010400", "\U0001044f"), ("\u00e0", "\U00010428"), ("k", "\U0001e943"),
        ("\x00", "\U0010ffff"), ("\u212a", "\u212b"), ("\u0130", "\u0131"), ("\u03c2", "\u03c3"),
    ]
    ranges = list(fixed)
    for _ in range(600):
        a, b = sorted(rng.sample(CORPUS, 2))
        ranges.append((a, b))
    for _ in range(300):
        a = rng.choice(CORPUS)
        b = chr(min(ord(a) + rng.randint(0, 40), 0x10FFFF))
        if 0xD800 <= ord(b) <= 0xDFFF:
            continue
        ranges.append((a, b))
    cases = []
    for a, b in ranges:
        rng_text = _esc(a) + "-" + _esc(b)
        cases.append(("[" + rng_text + "]+", TEXT, IC))
        cases.append(("[^" + rng_text + "]+", TEXT, IC))
        lit = rng.choice(CORPUS)
        cases.append(("[" + rng_text + _esc(lit) + "]+", TEXT, IC))
    _assert_no_differences(cases)


def test_ignorecase_backreferences_match_python() -> None:
    # Pair every character with every character of its case orbit and with a
    # few unrelated ones; GROUPREF_UNI_IGNORE compares lower() only.
    orbit: dict[str, set[str]] = {}

    def link(a: str, b: str) -> None:
        merged = orbit.get(a, {a}) | orbit.get(b, {b})
        for ch in merged:
            orbit[ch] = merged

    for ch in CORPUS:
        for other in (chr(_sre.unicode_tolower(ord(ch))), ch.upper()[:1], ch.casefold()[:1]):
            link(ch, other)
    for key, values in _EXTRA_CASES.items():
        for v in values:
            link(chr(key), chr(v))
    rng = random.Random(7)
    pairs = []
    for ch in CORPUS:
        for other in sorted(orbit.get(ch, {ch})):
            pairs.append(ch + other)
        pairs.append(ch + rng.choice(CORPUS))
    text = "\x00".join(pairs)
    cases = [
        ("(.)\\1", text, IC),
        ("(?P<c>.)(?P=c)", text, IC),
        ("(?i)(.)\\1", text, PLAIN),
        ("(?i:(.)\\1)", text, PLAIN),
        ("(.)(?-i:\\1)", text, IC),
    ]
    words = []
    for _ in range(3000):
        w = "".join(rng.choice(CORPUS[:2900]) for _ in range(rng.randint(1, 4)))
        variant = "".join(rng.choice(sorted(orbit.get(c, {c}))) for c in w)
        words.append(w + "=" + variant)
    wtext = "\x00".join(words)
    cases += [
        ("([^=\\x00]+)=\\1(?![^\\x00])", wtext, IC),
        ("([^=\\x00]+)=\\1", wtext, IC),
    ]
    _assert_no_differences(cases)


def test_scoped_and_global_inline_flags_match_python() -> None:
    rng = random.Random(11)
    sample = rng.sample(CORPUS, 400)
    cases = []
    for ch in sample:
        e = _esc(ch)
        cases += [
            ("(?i)" + e + "+", TEXT, PLAIN),
            ("(?i:" + e + ")+", TEXT, PLAIN),
            ("(?-i:" + e + ")+", TEXT, IC),
            ("(?i:[" + e + "x])+", TEXT, PLAIN),
            ("x|(?i:" + e + "+)", TEXT, PLAIN),
        ]
    _assert_no_differences(cases)


def test_multiline_dotall_verbose_combinations_match_python() -> None:
    rng = random.Random(13)
    lines = ["".join(rng.choice(CORPUS) for _ in range(rng.randint(0, 6))) for _ in range(1500)]
    text = "\n".join(lines) + "\n"
    cases = []
    for ch in rng.sample(CORPUS, 150):
        e = _esc(ch)
        for flags in (
            {"ignore_case": True, "multiline": True},
            {"ignore_case": True, "dot_all": True},
            {"ignore_case": True, "multiline": True, "dot_all": True},
            {"ignore_case": True},
        ):
            cases.append(("^" + e + ".?", text, flags))
            cases.append((e + ".$", text, flags))
            cases.append(("(" + e + ")(.)\\1", text, flags))
        cases.append(("(?x) " + e + " + # trailing comment", text, IC))
        cases.append(("(?x)[ " + e + "]+", text, IC))
    _assert_no_differences(cases)


def test_ascii_flag_matches_python() -> None:
    rng = random.Random(17)
    cases = []
    for ch in rng.sample(CORPUS, 600):
        e = _esc(ch)
        cases.append(("(?a)" + e + "+", TEXT, IC))
        cases.append(("(?a)[^" + e + "]+", TEXT, IC))
        cases.append(("(?a)[" + e + "\\x00]+", TEXT, IC))
    for pattern in (
        r"(?a)\w+", r"(?a)\W+", r"(?a)\d+", r"(?a)\D+", r"(?a)\s+", r"(?a)\S+",
        r"(?a)[\w]+", r"(?a)[^\w]+", r"(?a)[a-z]+", r"(?a)[^a-z]+", r"(?a)[\da-f]+",
        r"(?a)\b.", r"(?a).\b", r"(?a)\B.", r"(?a:\w)+",
    ):
        cases.append((pattern, TEXT, IC))
        cases.append((pattern, TEXT, PLAIN))
    cases.append((r"(?a)\B", "", PLAIN))
    # (?u:...) switches back to Unicode categories (see _category_agreeing_text).
    cases.append((r"(?a)(?u:\w)+", _category_agreeing_text(), IC))
    cases.append((r"(?a)(?u:\w)+", _category_agreeing_text(), PLAIN))
    _assert_no_differences(cases)


@functools.cache
def _category_agreeing_text() -> str:
    # \w and \s follow the regex crate's Unicode definitions in the data plane,
    # with or without IGNORECASE (a pre-existing, case-independent difference
    # for characters such as U+0345 or U+24B6). Keep characters whose category
    # membership agrees for the character and for its lowercase.
    keep = []
    for ch in CORPUS:
        ok = True
        for cat in ("\\w", "\\d", "\\s"):
            for probe in (ch, chr(_sre.unicode_tolower(ord(ch)))):
                py = re.fullmatch(cat, probe) is not None
                native = regex_search("\\A" + cat + "\\Z", probe) is not None
                ok &= py == native
        if ok:
            keep.append(ch)
    return "".join(keep)


def test_categories_inside_ignorecase_sets_match_python() -> None:
    text = _category_agreeing_text()
    assert len(text) > 2000
    rng = random.Random(19)
    cases = []
    for ch in rng.sample(CORPUS, 300):
        e = _esc(ch)
        for cat in ("\\w", "\\W", "\\d", "\\D", "\\s", "\\S"):
            cases.append(("[" + cat + e + "]+", text, IC))
            cases.append(("[^" + cat + e + "]+", text, IC))
    _assert_no_differences(cases)


@pytest.mark.parametrize(
    ("pattern", "flags"),
    [
        ("a(?i)b", PLAIN),
        ("(?i)a|(?m)b", PLAIN),
        ("((?i)a)", PLAIN),
        ("(?a)(?u)x", PLAIN),
        ("(?au:x)", PLAIN),
        ("(?-a:x)", IC),
        ("(?L)x", IC),
        ("(?i-i:x)", PLAIN),
        ("(?i", PLAIN),
        ("(?ix", PLAIN),
        ("(a)\\2", IC),
        ("(a\\1)", IC),
        ("[b-a]", IC),
        ("[\\w-z]", IC),
        ("\\q", IC),
        ("[\\q]", IC),
        ("a**", IC),
        ("*a", IC),
        ("^*", IC),
        ("\\777", IC),
        ("a{3,2}", IC),
        ("(?P<1>a)", IC),
        ("(?P=x)", IC),
        ("(?<n>a)", IC),
        ("(a", IC),
        ("a)", IC),
        ("[a", IC),
        ("\\", IC),
    ],
)
def test_invalid_patterns_are_rejected_like_python(pattern: str, flags: dict[str, bool]) -> None:
    assert _python_spans(pattern, "a", flags) == "error"
    assert _native_spans(pattern, "a", flags) == "error"


@pytest.mark.parametrize(
    ("pattern", "text", "flags"),
    [
        ("k", "\u212a", IC),  # KELVIN SIGN lowercases to k
        ("\u0130", "i", IC),  # LATIN CAPITAL I WITH DOT ABOVE lowercases to i
        ("s", "\u017f", IC),  # _casefix: long s
        ("\u03c3", "\u03c2", IC),  # _casefix: final sigma
        ("\u00b5", "\u039c", IC),  # micro sign
        ("\u0390", "\u1fd3", IC),  # _casefix entry whose key is cased only via full uppercase
        ("(.)\\1", "s\u017f", IC),  # back-references compare lower() only: no match
        ("(.)\\1", "\u212ak", IC),
        ("[\U00010400x]", "\U00010400", IC),  # gh-126505: matches (3.12.3 did not)
        ("[\u00e0-\U00010428]", "\U00010400", IC),  # RANGE_UNI_IGNORE checks upper()
        ("ß", "\u1e9e", IC),  # ß is not cased in sre: no match
    ],
)
def test_documented_cases(pattern: str, text: str, flags: dict[str, bool]) -> None:
    assert _native_spans(pattern, text, flags) == _python_spans(pattern, text, flags)


@pytest.mark.parametrize(
    ("pattern", "text", "flags", "expected"),
    [
        # Non-BMP literals in multi-item sets are lowered (3.12.3: [], then [((0, 3),)];
        # a lower-case literal behaved the same before the fix).
        ("[\U00010400x]", "\U00010400\U00010428\U00010401", IC, [((0, 1),), ((1, 2),)]),
        ("[^\U00010400x]+", "\U00010400\U00010401\U00010428X", IC, [((1, 2),)]),
        ("[\U00010428x]", "\U00010400\U00010428\U00010401", IC, [((0, 1),), ((1, 2),)]),
        ("(?i:[\U00010400\\d])+", "\U000104289\U00010400", PLAIN, [((0, 3),)]),
        # An uncased non-BMP literal matches only itself; x keeps the set case-insensitive.
        ("[\U0001f600x]+", "\U0001f600X", IC, [((0, 2),)]),
        # ASCII: a range past the BMP no longer tests the Unicode upper case (3.12.3: both match).
        ("(?a)[\ua7aa-\U00010000]", "\u0266\ua7aa", IC, [((1, 2),)]),
        ("(?a)[\U00010400x]", "\U00010400\U00010428X", IC, [((0, 1),), ((2, 3),)]),
    ],
)
def test_oracle_follows_gh126505(pattern: str, text: str, flags: dict[str, bool], expected: list) -> None:
    assert _python_spans(pattern, text, flags) == expected
    assert _native_spans(pattern, text, flags) == expected


def test_gh126505_oracle_patch_matches_interpreter() -> None:
    source = inspect.getsource(_compiler._optimize_charset)
    if LIVE_RE_HAS_GH126505:
        # Nothing is patched; the live function is the corrected one.
        assert "av = fixup(av)" in source and "assert op is LITERAL" in source
    else:
        # The patch applies to exactly this interpreter's function.
        assert all(source.count(old) == 1 for old, _ in _GH126505_HUNKS)
        assert _gh126505_optimize_charset() is not _compiler._optimize_charset
