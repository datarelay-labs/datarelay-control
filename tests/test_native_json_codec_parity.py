"""Differential tests: the Rust JSON codec must match CPython's ``json`` exactly.

Every case runs through ``json.dumps`` / ``json.loads`` and the native
``json_dumps`` / ``json_dumps_bytes`` / ``json_loads`` with the option sets used
on the delivery path, comparing output text (or the raised exception type,
message and JSONDecodeError position).
"""

from __future__ import annotations

import datetime as dt
import decimal
import enum
import json
import math
import random

import pytest

from app.runtime.dataplane import json_dumps, json_dumps_bytes, json_loads, json_loads_many

OPTION_SETS: list[dict] = [
    {},
    {"separators": (",", ":")},
    {"ensure_ascii": False, "separators": (",", ":"), "allow_nan": False},
    {"sort_keys": True, "separators": (",", ":"), "ensure_ascii": False, "default": str},
    {"default": str},
    {"ensure_ascii": False},
    {"sort_keys": True},
    {"allow_nan": False},
]


class Color(enum.IntEnum):
    RED = 3


class MyStr(str):
    pass


class MyInt(int):
    def __repr__(self) -> str:  # must be ignored, like int.__repr__ in the C encoder
        return "MyInt!"


class MyFloat(float):
    def __repr__(self) -> str:
        return "MyFloat!"


class MyDict(dict):
    pass


class MyList(list):
    pass


def _outcome(fn, *args, **kwargs):
    try:
        return ("ok", fn(*args, **kwargs))
    except Exception as exc:  # noqa: BLE001 - the exception itself is compared
        detail = (type(exc), str(exc))
        if isinstance(exc, json.JSONDecodeError):
            detail += (exc.pos, exc.lineno, exc.colno, exc.doc)
        return ("err", detail)


def _same_value(a, b) -> bool:
    """Structural equality including types, key order and NaN."""

    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        return (math.isnan(a) and math.isnan(b)) or (a == b and math.copysign(1, a) == math.copysign(1, b))
    if isinstance(a, dict):
        return list(a) == list(b) and all(_same_value(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same_value(x, y) for x, y in zip(a, b))
    return a == b


def assert_dumps_parity(obj, **opts) -> None:
    expected = _outcome(json.dumps, obj, **opts)
    actual = _outcome(json_dumps, obj, **opts)
    assert actual == expected, (obj, opts)
    expected_bytes = _outcome(lambda: json.dumps(obj, **opts).encode("utf-8"))
    actual_bytes = _outcome(json_dumps_bytes, obj, **opts)
    assert actual_bytes == expected_bytes, (obj, opts)


def assert_loads_parity(doc) -> None:
    expected = _outcome(json.loads, doc)
    actual = _outcome(json_loads, doc)
    assert expected[0] == actual[0], (doc, expected, actual)
    if expected[0] == "ok":
        assert _same_value(actual[1], expected[1]), (doc, expected, actual)
    else:
        assert actual == expected, doc


SCALARS = [
    None,
    True,
    False,
    0,
    -1,
    2**53,
    2**53 + 1,
    -(2**63),
    2**63,
    2**64 + 7,
    -(10**40),
    0.0,
    -0.0,
    0.1,
    1e16,
    1e-7,
    5e-324,
    1.7976931348623157e308,
    123456789.123456789,
    float("nan"),
    float("inf"),
    float("-inf"),
    "",
    "plain",
    "quote\" backslash\\ slash/",
    "\x00\x01\x08\t\n\x0b\x0c\r\x1f\x7f\x80\x9f",
    "é中文한글",
    "emoji \U0001f600 \U0001f469‍\U0001f4bb",
    "  ﻿￿",
    "lone \ud800 high",
    "lone \udfff low",
    "pair as two 😀 code points",
    Color.RED,
    MyStr("sub"),
    MyInt(5),
    MyFloat(2.5),
    (1, "a"),
]


@pytest.mark.parametrize("opts", OPTION_SETS)
def test_dumps_scalars_and_containers(opts) -> None:
    for value in SCALARS:
        assert_dumps_parity(value, **opts)
        assert_dumps_parity([value, {"k": value}], **opts)
    assert_dumps_parity({"b": 1, "a": [1, 2, {"z": None, "y": [True]}], "": {}}, **opts)
    assert_dumps_parity(MyDict(b=1, a=2), **opts)
    assert_dumps_parity(MyList([1, MyList([2])]), **opts)
    assert_dumps_parity([[], {}, (), [[]]], **opts)


@pytest.mark.parametrize("opts", OPTION_SETS)
def test_dumps_dict_keys(opts) -> None:
    keys = [1, -5, 2**70, 1.5, float("nan"), float("inf"), True, False, None, MyStr("s"), "\ud800k", Color.RED]
    for key in keys:
        assert_dumps_parity({key: "v"}, **opts)
    assert_dumps_parity({"b": 1, "a": 2, "\U0001f600": 3, "￿": 4, "\ud800": 5}, **opts)
    assert_dumps_parity({1: "a", "b": 2}, **opts)  # mixed keys: TypeError only with sort_keys
    assert_dumps_parity({(1, 2): "tuple key"}, **opts)
    assert_dumps_parity({dt.date(2024, 1, 2): "date key"}, **opts)
    assert_dumps_parity({decimal.Decimal("1.5"): "decimal key"}, **opts)
    assert_dumps_parity({frozenset(): "set key"}, **opts)


@pytest.mark.parametrize("opts", OPTION_SETS)
def test_dumps_non_json_values(opts) -> None:
    values = [
        dt.datetime(2024, 1, 2, 3, 4, 5),
        dt.datetime(2024, 1, 2, 3, 4, 5, 6, tzinfo=dt.timezone.utc),
        decimal.Decimal("1.10"),
        b"x",
        {1, 2},
    ]
    for value in values:
        assert_dumps_parity(value, **opts)
        assert_dumps_parity({"v": [value]}, **opts)


def test_dumps_circular_references() -> None:
    a: list = []
    a.append(a)
    d: dict = {}
    d["self"] = d
    for opts in OPTION_SETS:
        assert_dumps_parity(a, **opts)
        assert_dumps_parity(d, **opts)

    class Loop:
        pass

    loop = Loop()
    assert_dumps_parity(loop, default=lambda o: o)
    assert_dumps_parity(loop, default=lambda o: [o])
    shared = [1]
    assert_dumps_parity([shared, shared, {"x": shared}])


def test_dumps_default_errors_propagate() -> None:
    def boom(obj):
        raise RuntimeError(f"cannot encode {type(obj).__name__}")

    assert_dumps_parity({"a": dt.time(1, 2)}, default=boom)
    assert_dumps_parity([dt.time(1, 2)], default=lambda o: None)


def test_dumps_deep_nesting() -> None:
    def nested(depth: int, kind: str):
        value: object = 1
        for _ in range(depth):
            value = [value] if kind == "list" else {"k": value}
        return value

    for kind in ("list", "dict"):
        assert json_dumps(nested(5000, kind)) == json.dumps(nested(5000, kind))
        with pytest.raises(RecursionError, match="maximum recursion depth exceeded while encoding a JSON object"):
            json_dumps(nested(20000, kind))


LOAD_DOCS = [
    "{}",
    "[]",
    ' {"a": 1, "b": [true, false, null], "c": {"d": "e"}} ',
    "9007199254740993",
    "-9223372036854775809",
    "123456789012345678901234567890",
    "1.0",
    "-0.0",
    "1e400",
    "-1e-400",
    "0.1",
    "1E+2",
    "NaN",
    "Infinity",
    "-Infinity",
    '{"a": 1, "a": 2, "b": 3}',
    '"\\ud83d\\ude00"',
    '"\\ud800"',
    '"\\udc00\\ud800"',
    '"\\ud800\\u0041"',
    '"\\ud800x"',
    '"\\u00e9\\n\\t\\/\\b\\f\\r\\"\\\\"',
    '"raw 中 \U0001f600"',
    "",
    " ",
    "[1,]",
    '{"a":1,}',
    '{"a" 1}',
    "{1: 2}",
    "[1 2]",
    '"\\x"',
    '"\\u12"',
    '"\\ud800\\u',
    '"unterminated',
    '"ctrl \x01 char"',
    "01",
    "1.",
    "1e",
    "1e+",
    "-",
    "NaNx",
    "tru",
    "nul",
    "[1]x",
    "﻿{}",
    "{\n  \"a\": [1,\n  2,\n  oops]\n}",
    "1" * 5000,
]


@pytest.mark.parametrize("doc", LOAD_DOCS)
def test_loads_str_documents(doc: str) -> None:
    assert_loads_parity(doc)


@pytest.mark.parametrize("doc", LOAD_DOCS)
def test_loads_bytes_documents(doc: str) -> None:
    raw = doc.encode("utf-8", "surrogatepass")
    assert_loads_parity(raw)
    assert_loads_parity(bytearray(raw))


@pytest.mark.parametrize(
    "raw",
    [
        '{"a": "é"}'.encode("utf-8-sig"),
        '{"a": "é"}'.encode("utf-16"),
        '{"a": "é"}'.encode("utf-16-le"),
        '{"a": "é"}'.encode("utf-16-be"),
        '{"a": "é"}'.encode("utf-32"),
        '{"a": "é"}'.encode("utf-32-le"),
        '{"a": "é"}'.encode("utf-32-be"),
        b'{"a": "\xff"}',
        b'{"a": "\xed\xa0\x80"}',
        b"\x00",
        b"1",
        b"",
        b'"\xc3"',
    ],
)
def test_loads_bytes_encodings(raw: bytes) -> None:
    assert_loads_parity(raw)


def test_loads_type_errors_and_depth() -> None:
    for bad in (1, None, 1.5, ["[]"], memoryview(b"[]")):
        assert_loads_parity(bad)
    for opener, closer in (("[", "]"), ('{"k":', "}")):
        doc = opener * 5000 + "1" + closer * 5000
        assert json.dumps(json_loads(doc)) == json.dumps(json.loads(doc))
        deep = opener * 20000 + "1" + closer * 20000
        with pytest.raises(RecursionError, match="maximum recursion depth exceeded while decoding a JSON"):
            json_loads(deep)


def test_loads_many_keeps_order_and_errors() -> None:
    items = ['{"a":1}', "[1,", b"2", "﻿1", "3"]
    out = json_loads_many(items)
    assert [ok for ok, _ in out] == [True, False, True, False, True]
    assert out[0][1] == {"a": 1}
    assert isinstance(out[1][1], json.JSONDecodeError)
    assert (out[1][1].msg, out[1][1].pos) == ("Expecting value", 3)
    assert out[2][1] == 2 and out[4][1] == 3


def _random_string(rng: random.Random) -> str:
    pools = [
        "abcxyz",
        "\x00\x1f\x7f\"\\/",
        "é中 ﻿",
        "\U0001f600\U0001f469‍",
        "\ud800􏰀\udfff",
    ]
    return "".join(rng.choice(rng.choice(pools)) for _ in range(rng.randint(0, 8)))


def _random_value(rng: random.Random, depth: int = 0):
    choice = rng.randint(0, 9 if depth < 4 else 5)
    if choice == 0:
        return rng.choice([None, True, False])
    if choice == 1:
        return rng.choice([rng.randint(-(2**70), 2**70), rng.randint(-1000, 1000), 2**53 + rng.randint(-2, 2)])
    if choice == 2:
        return rng.choice(
            [rng.uniform(-1e300, 1e300), rng.random(), float(rng.randint(-10, 10)), rng.uniform(-1, 1) * 1e-310]
        )
    if choice in (3, 4, 5):
        return _random_string(rng)
    if choice in (6, 7):
        return [_random_value(rng, depth + 1) for _ in range(rng.randint(0, 4))]
    return {_random_string(rng): _random_value(rng, depth + 1) for _ in range(rng.randint(0, 4))}


def test_generated_round_trips() -> None:
    rng = random.Random(5425)
    for _ in range(1500):
        value = _random_value(rng)
        for opts in OPTION_SETS:
            assert_dumps_parity(value, **opts)
        assert_loads_parity(json.dumps(value))
        assert_loads_parity(json.dumps(value, ensure_ascii=False))
        text = json.dumps(value, ensure_ascii=False)
        assert_loads_parity(text.encode("utf-8", "surrogatepass"))
