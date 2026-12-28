#!/usr/bin/env python3
"""Regenerate the drc-jsonata conformance fixtures.

The fixtures record, for every case, the outcome produced by the reference
engine that drc-jsonata replaces (jsonata-python 0.7.2), so the Rust test
`tests/conformance.rs` can run fully offline.

* ``suite.json`` vendors the official jsonata-js test suite
  (https://github.com/jsonata-js/jsonata, ``test/test-suite``; MIT license,
  see ``LICENSE-jsonata-js``) with the jsonata-js expectation and the
  jsonata-python outcome of each case.
* ``repo_corpus.json`` holds every JSONata expression used by this repository
  (product templates, tests, UI defaults) evaluated against sample events.

Usage (in an environment with ``jsonata-python==0.7.2`` installed)::

    python generate_fixtures.py /path/to/jsonata-js-checkout [commit]
    python generate_fixtures.py --repo-only
"""

from __future__ import annotations

import glob
import json
import math
import os
import signal
import sys
from typing import Any

import jsonata  # type: ignore[import-untyped]

HERE = os.path.dirname(os.path.abspath(__file__))
CASE_TIMEOUT_SECONDS = 30
# Results larger than this are stored as a digest to keep the fixtures small.
MAX_INLINE_RESULT_BYTES = 65536


class _CaseTimeout(Exception):
    pass


def _alarm(_signum: int, _frame: Any) -> None:
    raise _CaseTimeout()


def encode(value: Any, flags: set[str]) -> Any:
    """Convert a jsonata-python result to plain JSON."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            flags.add("non_finite_float")
            return None
        return value
    if isinstance(value, list):
        return [encode(v, flags) for v in value]
    if isinstance(value, dict):
        return {str(k): encode(v, flags) for k, v in value.items()}
    # Functions and other host objects have no JSON form; drc-jsonata emits null.
    flags.add("function_output")
    return None


def scrub(value: Any) -> tuple[Any, bool]:
    """Make strings representable as UTF-8.

    Python strings may hold UTF-16 surrogate code points (JSONata ``\\uD800``
    escapes); drc-jsonata strings are UTF-8. Adjacent high/low surrogates are
    joined and lone ones become U+FFFD, which is what drc-jsonata does.
    """
    if isinstance(value, str):
        fixed = value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        return fixed, fixed != value
    if isinstance(value, list):
        items = [scrub(v) for v in value]
        return [v for v, _ in items], any(c for _, c in items)
    if isinstance(value, dict):
        changed = False
        out = {}
        for k, v in value.items():
            k2, c1 = scrub(k)
            v2, c2 = scrub(v)
            out[k2] = v2
            changed = changed or c1 or c2
        return out, changed
    return value, False


def fnv1a64(data: bytes) -> str:
    """FNV-1a 64-bit digest, mirrored by the Rust harness."""
    h = 0xCBF29CE484222325
    for byte in data:
        h ^= byte
        h = (h * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"


def outcome(expr: str, data: Any, bindings: Any, timelimit: Any = None, depth: Any = None) -> dict[str, Any]:
    flags: set[str] = set()
    signal.alarm(CASE_TIMEOUT_SECONDS)
    try:
        kwargs = {}
        if timelimit is not None:
            kwargs["timeout"] = timelimit
        if depth is not None:
            kwargs["stack"] = depth
        compiled = jsonata.Jsonata(expr, **kwargs)
        result = compiled.evaluate(data, bindings)
    except _CaseTimeout:
        return {"skip": "reference engine exceeded the harness time limit"}
    except Exception as exc:  # noqa: BLE001 - every failure is recorded as evidence
        code = getattr(exc, "error", None)
        if code is None or not hasattr(exc, "location"):
            code = type(exc).__name__
        position = getattr(exc, "location", None) if hasattr(exc, "error") else None
        message, _ = scrub(str(exc))
        return {"error": {"code": str(code), "message": message, "position": position}}
    finally:
        signal.alarm(0)
    if result is None:
        return {"undefined": True}
    encoded, changed = scrub(encode(result, flags))
    if changed:
        flags.add("lone_surrogates")
    text = json.dumps(encoded, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    out: dict[str, Any]
    if len(text) > MAX_INLINE_RESULT_BYTES:
        out = {"result_digest": fnv1a64(text), "result_bytes": len(text)}
    else:
        out = {"result": encoded}
    if flags:
        out["flags"] = sorted(flags)
    return out


def load_suite(root: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    suite_dir = os.path.join(root, "test", "test-suite")
    datasets = {}
    for path in sorted(glob.glob(os.path.join(suite_dir, "datasets", "*.json"))):
        with open(path, encoding="utf-8") as fh:
            datasets[os.path.splitext(os.path.basename(path))[0]] = json.load(fh)
    cases = []
    for path in sorted(glob.glob(os.path.join(suite_dir, "groups", "*", "*.json"))):
        group = os.path.basename(os.path.dirname(path))
        name = os.path.splitext(os.path.basename(path))[0]
        with open(path, encoding="utf-8") as fh:
            loaded = json.load(fh)
        entries = loaded if isinstance(loaded, list) else [loaded]
        for index, case in enumerate(entries):
            case_id = f"{group}/{name}" + (f"[{index}]" if isinstance(loaded, list) else "")
            expr = case.get("expr")
            if expr is None and "expr-file" in case:
                with open(os.path.join(os.path.dirname(path), case["expr-file"]), encoding="utf-8") as fh:
                    expr = fh.read()
            entry: dict[str, Any] = {"id": case_id, "expr": expr}
            if "data" in case:
                entry["data"] = case["data"]
            elif case.get("dataset") is not None:
                entry["dataset"] = case["dataset"]
            for key in ("bindings", "timelimit", "depth", "unordered"):
                if case.get(key) is not None:
                    entry[key] = case[key]
            if "code" in case:
                entry["js"] = {"code": case["code"]}
            elif case.get("undefinedResult"):
                entry["js"] = {"undefined": True}
            elif "result" in case:
                entry["js"] = {"result": case["result"]}
            else:
                entry["js"] = {"code": (case.get("error") or {}).get("code")}
            cases.append(entry)
    return datasets, cases


def suite_fixture(root: str, commit: str) -> dict[str, Any]:
    datasets, cases = load_suite(root)
    for case in cases:
        if "data" in case:
            data = case["data"]
        elif "dataset" in case:
            data = json.loads(json.dumps(datasets[case["dataset"]]))
        else:
            data = None
        case["python"] = outcome(
            case["expr"], data, case.get("bindings") or None, case.get("timelimit"), case.get("depth")
        )
        scrubbed = []
        for key in ("expr", "data", "bindings", "js"):
            if key in case:
                case[key], changed = scrub(case[key])
                if changed:
                    scrubbed.append(key)
        if scrubbed:
            case["lone_surrogates"] = scrubbed
    return {
        "source": "https://github.com/jsonata-js/jsonata test/test-suite",
        "commit": commit,
        "license": "MIT, Copyright (c) 2016 IBM Corporation; see LICENSE-jsonata-js",
        "reference": "jsonata-python 0.7.2",
        "datasets": datasets,
        "cases": cases,
    }


def timestamp_utc_field(path: str) -> str:
    # frontend/src/utils/timestampUtcTransformTemplate.ts buildTimestampUtcFieldJsonataExpression
    return "\n".join(
        [
            "$fromMillis(",
            f'  $type({path}) = "number"',
            f"    ? ({path} < 100000000000 ? {path} * 1000 : {path})",
            f"    : $toMillis($string({path}))",
            ")",
        ]
    )


def timestamp_utc_full_event(path: str, out: str = "timestamp") -> str:
    # frontend/src/utils/timestampUtcTransformTemplate.ts buildTimestampUtcFullEventJsonataTemplate
    return "\n".join(
        [
            "$merge([$, {",
            f'  "{out}": $fromMillis(',
            f'    $type({path}) = "number"',
            f"      ? ({path} < 100000000000 ? {path} * 1000 : {path})",
            f"      : $toMillis($string({path}))",
            "  )",
            "}])",
        ]
    )


REPO_EXPRESSIONS = [
    # tests/test_full_event_mapping.py JSONATA_EXPRESSION
    '{\n  "timestamp": creationTime,\n  "event_type": "user_account",\n  "user": username,\n'
    '  "domain": $split(username, "@")[1],\n  "auth_method": allowedLoginMethod,\n  "roles": roles,\n'
    '  "role_count": $count(roles),\n  "account_locked": locked,\n  "mfa_enabled": totpEnabled\n}',
    '{"x": a}',
    '{"x": a, "y": b}',
    # tests/test_expression_operators.py, tests/test_per_field_advanced_transform.py
    "$string(event_severity)",
    "event_severity * 2",
    "event_severity >= 3 ? 8 : 3",
    'username & "@" & domain',
    'vendor & "_" & product',
    # frontend defaults and tests
    "1",
    "vendor",
    "vendor & product",
    "$.message",
    '{ "user": username }',
    '{"event_id": id}',
    '$merge([$, { "host": hostname }])',
    '{ "id": id }',
    "host",
    "message",
    "1+1",
    "jsonata_amount * 2",
    'eventName.includes("Delete") ? 8 : 3',
    timestamp_utc_field("timestamp"),
    timestamp_utc_field("creationTime"),
    timestamp_utc_field("event.created"),
    timestamp_utc_full_event("timestamp"),
    timestamp_utc_full_event("creationTime", "event_time_utc"),
    timestamp_utc_full_event("`@timestamp`", "ts"),
    # typical operator mappings
    '$lowercase(user.name) & "@" & $uppercase(domain)',
    "$number(port) + 1",
    '$join(roles, ",")',
    "$substring(message, 0, 5)",
    '$replace(message, /[0-9]+/, "#")',
    '$match(message, /(\\w+)=(\\w+)/).groups',
    '$contains(message, "error") ? "high" : "low"',
    "$exists(missing) ? 1 : 0",
    "$keys($)",
    "$sum(values) / $count(values)",
    "$round(ratio, 2)",
    "$formatNumber(amount, '#,##0.00')",
    "$sort(roles)",
    "$distinct(tags)",
    "$map(values, function($v){ $v * 2 })",
    "$filter(values, function($v){ $v > 1 })",
    "$reduce(values, function($a, $b){ $a + $b })",
    "{ \"severity\": severity ? severity : \"unknown\" }",
    "big",
    "big + 1",
    "$string(big)",
    "precise",
    "$string(precise)",
    "nested.deep.value",
    "$toMillis(creationTime)",
    "$fromMillis(1700000000123)",
    "$now() = $now()",
    "$type(locked)",
    "$boolean(totpEnabled)",
    "$count(roles[$ = 'admin'])",
    "roles[0]",
    "$single(roles[$ = 'admin'])",
    "$spread({\"a\": 1, \"b\": 2})",
    "$each($, function($v, $k){ $k })",
    "$sift($, function($v){ $type($v) = 'string' })",
    "$base64encode(username)",
    "$encodeUrlComponent(message)",
    "$pad(vendor, 10, '-')",
    "$split(message, ' ')",
    "$trim('  x  ')",
    "$abs(-5.5) + $floor(2.7) + $ceil(2.1)",
    "$power(2, 10)",
    "$sqrt(16)",
    "$formatInteger(1234, 'w')",
    "$parseInteger('1,234', '#,##0')",
    "$formatBase(255, 16)",
    "$error('boom')",
    "$assert(false, 'nope')",
    "unknown_fn(1)",
    "event_severity >=",
    "a $ b",
    "x ? 1",
    "$.",
]

TIMESTAMPS = [
    "2024-01-15T10:30:00Z",
    "2024-01-15T10:30:00.123Z",
    "2024-01-15T10:30:00.123456Z",
    "2024-01-15T10:30:00+09:00",
    "2024-01-15T10:30:00.5-05:30",
    "2024-01-15 10:30:00",
    "2024-01-15",
    "20240115T103000Z",
    "2024",
    "1705314600",
    "not a date",
    "",
    1705314600,
    1705314600123,
    1705314600.5,
    None,
]

SAMPLE_EVENTS: list[Any] = [
    {
        "creationTime": "2024-01-15T10:30:00Z",
        "username": "alice@example.com",
        "allowedLoginMethod": "password",
        "roles": ["admin", "user"],
        "locked": False,
        "totpEnabled": True,
        "event_severity": 4,
        "domain": "example.com",
        "vendor": "Acme",
        "product": "Gateway",
        "message": "user=alice action=login error 42",
        "id": "evt-1",
        "hostname": "host-1",
        "host": "host-1",
        "eventName": "DeleteBucket",
        "jsonata_amount": 12.5,
        "a": 1,
        "b": [1, 2],
        "user": {"name": "Alice"},
        "port": "8080",
        "values": [1, 2, 3.5],
        "ratio": 2.675,
        "amount": 1234567.891,
        "tags": ["x", "y", "x"],
        "severity": None,
        "big": 123456789012345678901234567890,
        "precise": 9007199254740993,
        "nested": {"deep": {"value": [1, {"k": None}]}},
        "timestamp": "2024-01-15T10:30:00.123+02:00",
        "event": {"created": 1705314600},
        "@timestamp": "2024-01-15T10:30:00Z",
    },
    {"username": "bob", "roles": [], "event_severity": 1, "message": "", "values": []},
    {"roles": "single", "event_severity": "3", "vendor": None, "values": [1]},
    [{"a": 1}, {"a": 2}],
    None,
    "scalar",
    42,
]


# Every built-in function applied to null and to mixed null arguments: mappings
# routinely meet null fields, and the reference engine fails on some of them
# with plain Python exceptions that drc-jsonata must reproduce.
BUILTINS = [
    "string", "length", "substring", "substringBefore", "substringAfter", "uppercase", "lowercase",
    "trim", "pad", "contains", "split", "join", "match", "replace", "eval", "base64encode",
    "base64decode", "encodeUrlComponent", "encodeUrl", "decodeUrlComponent", "decodeUrl",
    "formatNumber", "formatBase", "formatInteger", "parseInteger", "number", "abs", "floor", "ceil",
    "round", "power", "sqrt", "boolean", "not", "exists", "count", "sum", "max", "min", "average",
    "append", "reverse", "sort", "distinct", "zip", "keys", "lookup", "spread", "merge", "each",
    "sift", "type", "map", "filter", "single", "reduce", "fromMillis", "toMillis", "clone", "error",
    "assert",
]
NULL_ARGUMENT_SHAPES = [
    "n", "null", "n, n", "n, 1", "n, 'x'", "'x', n", "1, n", "[1, 2], n", "n, n, n", "'abc', 1, n",
    "'abc', 'b', n", "'abc', n, 'c'", "'abc', 'b', 'c', n", "'abc', /b/, n", "'abc', /b/, 'c', n",
    "[1, 2], function($v){ $v }, n", "{'a': 1}, n", "1, '#', n", "1, '[Y]', n", "'2020', n",
]


def repo_fixture() -> dict[str, Any]:
    inputs = list(SAMPLE_EVENTS)
    for ts in TIMESTAMPS:
        inputs.append({"timestamp": ts, "creationTime": ts, "event": {"created": ts}, "@timestamp": ts})
    cases = []
    for ei, expr in enumerate(REPO_EXPRESSIONS):
        for di, data in enumerate(inputs):
            case = {"id": f"repo/{ei:03d}/{di:02d}", "expr": expr, "data": data}
            case["python"] = outcome(expr, json.loads(json.dumps(data)), None)
            cases.append(case)
    null_event = {"n": None, "s": "x", "a": [None, 1]}
    for fi, name in enumerate(BUILTINS):
        for si, shape in enumerate(NULL_ARGUMENT_SHAPES):
            expr = f"${name}({shape})"
            case = {"id": f"null-args/{fi:02d}/{si:02d}", "expr": expr, "data": null_event}
            case["python"] = outcome(expr, json.loads(json.dumps(null_event)), None)
            cases.append(case)
    for i, expr in enumerate(["a", "a[0]", "a[1]", "$string(a)", "a = null", "n = null", "n != null", "n + 1", "n & 'x'",
                              "n ? 1 : 2", "n and true", "n in [null]", "[n, n]", "{'k': n}", "$count(a)", "-n",
                              "n < 1", "n = n", "s.n", "n.s", "n[0]", "$sort(a)", "a ~> $sum()", "$merge([n])"]):
        case = {"id": f"null-ops/{i:02d}", "expr": expr, "data": null_event}
        case["python"] = outcome(expr, json.loads(json.dumps(null_event)), None)
        cases.append(case)
    # Sorting large inputs with consistent and inconsistent comparators: the
    # result order depends on the exact merge strategy (CPython's listsort).
    sort_expressions = [
        "$sort([1..300].(($ * 7919) % 211))",
        "$sort([1..300].(($ * 7919) % 211), function($a, $b){ $a > $b })",
        "$sort([1..300].(($ * 7919) % 211), function($a, $b){ ($a % 3) > ($b % 5) })",
        "$sort([1..300].(($ * 7919) % 211), function($a, $b){ ($a + $b) % 2 = 1 })",
        "$sort([1..257].{'k': ($ * 31) % 13, 'i': $}, function($a, $b){ $a.k >= $b.k }).i",
        "$sort([1..257].{'k': ($ * 31) % 13, 'i': $}, function($a, $b){ $a.k > $b.k }).i",
        "([1..300].{'k': ($ * 7919) % 211, 'i': $})^(>k, i).i",
        "$sort([1..1000].$string(($ * 7919) % 1009))",
    ]
    for i, expr in enumerate(sort_expressions):
        case = {"id": f"sort/{i:02d}", "expr": expr, "data": None}
        case["python"] = outcome(expr, None, None)
        cases.append(case)
    return {"reference": "jsonata-python 0.7.2", "cases": cases}


def write(name: str, payload: dict[str, Any]) -> None:
    with open(os.path.join(HERE, name), "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        fh.write("\n")


def main() -> None:
    signal.signal(signal.SIGALRM, _alarm)
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 10000))
    args = sys.argv[1:]
    only_repo = "--repo-only" in args
    args = [a for a in args if a != "--repo-only"]
    if not only_repo:
        root = args[0]
        commit = args[1] if len(args) > 1 else "unknown"
        write("suite.json", suite_fixture(root, commit))
    write("repo_corpus.json", repo_fixture())


if __name__ == "__main__":
    main()
