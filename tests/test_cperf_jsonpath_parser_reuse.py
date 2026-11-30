"""JSONPath parser reuse must retain upstream grammar, errors and isolation."""
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from jsonpath_ng import parse
from jsonpath_ng.exceptions import JsonPathParserError

from app.parsers import jsonpath_parser as jp
from app.runtime.errors import ParserError


def signature(ast, data):
    return [(match.value, str(match.full_path)) for match in jp.find_matches_compiled(ast, data)]


def upstream(path):
    try:
        return parse(path)
    except JsonPathParserError as exc:
        raise ParserError(f"Invalid JSONPath expression: {path!r} ({exc})") from exc


def outcome(fn, path, data):
    try:
        return ("ok", signature(fn(path), data))
    except Exception as exc:
        return ("error", type(exc).__name__, str(exc))


def test_reuses_one_parser_for_distinct_cache_misses(monkeypatch):
    monkeypatch.setattr(jp, "_parser", None)
    jp._compile.cache_clear()
    try:
        with patch.object(jp, "JsonPathParser", wraps=jp.JsonPathParser) as constructor:
            first = jp.compile_jsonpath("$.f0")
            for i in range(1, 64):
                jp.compile_jsonpath(f"$.f{i}")
            assert constructor.call_count == 1
            assert first is jp.compile_jsonpath("$.f0")
            assert jp._compile.cache_info().maxsize == 1024
    finally:
        jp._compile.cache_clear()


def test_grammar_and_error_recovery_match_fresh_upstream():
    data = {"a.b": 5, "a": {"b": 7}, "items": [{"id": 2}, {"id": 3}],
            "unicode": {"한글": 9}, "": 4}
    paths = ["$", "$.a.b", "$['a.b']", "$['']", "$.items[*].id",
             "$.items[-1].id", "$.items[-9]", "$.items[0:2]", "$..id",
             "$['unicode']['한글']", "$.missing", "$[", "$$$",
             "$['unterminated", "$.items[0].id", "$.a.b", "$.items[0,1]"]
    for path in paths:
        assert outcome(jp._parse_uncached, path, data) == outcome(parse, path, data)
        assert outcome(jp.compile_jsonpath, path, data) == outcome(upstream, path, data)


def test_concurrent_unique_misses_and_errors():
    paths = [f"$.fields.f{i}" for i in range(80)]
    paths[::13] = ["$["] * len(paths[::13])
    paths[::17] = ["$['unterminated"] * len(paths[::17])
    data = {"fields": {f"f{i}": i for i in range(80)}}
    expected = [outcome(upstream, p, data) for p in paths]
    jp._compile.cache_clear()
    try:
        with ThreadPoolExecutor(max_workers=8) as executor:
            actual = list(executor.map(lambda p: outcome(jp.compile_jsonpath, p, data), paths))
        assert actual == expected
    finally:
        jp._compile.cache_clear()
