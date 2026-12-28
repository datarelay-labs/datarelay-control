"""Rust data-plane parity for enrichment, expressions, field paths and regex mapping.

Expected values were captured from the pre-migration Python implementation (0cdea717) and
pin exact behavior across the Rust port: unicode, integers beyond 2**53 and 64 bits,
-0.0/inf/nan floats, missing paths, nested arrays and override policies.
"""

from __future__ import annotations

import copy
import dataclasses
import math
from typing import Any

import pytest

from app.enrichers.expression_evaluator import evaluate_calculated_expression, evaluate_condition_expression
from app.enrichers.field_paths import get_field_value, has_field_value
from app.enrichers.payload_safety import sanitize_delivery_event
from app.enrichers.rule_executor import execute_enrichment
from app.mappers.mapper import apply_mappings_with_results

NAN = float("nan")
INF = float("inf")
BIG = 2**53 + 1
HUGE = 2**80 + 7

EVENT = {
    "name": "Ünïcødé naïve 漢字 🙂",
    "msg": "src=10.0.0.1 dst=10.0.0.2 action=allow user=joé",
    "big": BIG,
    "huge": HUGE,
    "neghuge": -HUGE,
    "i64max": 2**63 - 1,
    "i64min": -(2**63),
    "f": 0.1,
    "neg0": -0.0,
    "inf": INF,
    "nan": NAN,
    "fbig": 1e308,
    "zero": 0,
    "t": True,
    "none": None,
    "empty": "",
    "ws": "  padded  ",
    "num_s": "42",
    "region": "us-east-1",
    "sev": "3",
    "sev_i": 3,
    "ts": "2024-02-29T23:59:59.123456+09:00",
    "epoch_ms": 1700000000123,
    "a": {"b": {"c": [1, {"d": "deep"}, [BIG, [HUGE, -0.0]]]}},
    "arr": [10, "x", None, {"y": [1, 2, 3]}, []],
    "roles": ["executive", "sys_admin"],
    "_internal": "x",
    "nested": {"_hidden": 1, "__dunder": 2, "keep": [{"__x": 1, "ok": 2}]},
}

ENRICHMENTS = {
    "static": {"static_a": "v", "big": 1, "new_big": HUGE, "f": -0.0, "nan_v": NAN, "tmpl": "{{name}}",
               "list_v": [1, [2, [3]]]},
    "calculated": {"__rules": {
        "calc1": {"type": "calculated", "expression": "{{big}} + 1"},
        "calc2": {"type": "calculated", "expression": "{{huge}} * 2"},
        "calc3": {"type": "calculated", "expression": "1 / 0"},
        "calc4": {"type": "calculated", "expression": "1 +"},
        "name": {"type": "calculated", "expression": "upper({{name}})"},
        "a.b.new": {"type": "calculated", "expression": "{{f}} + 0.2"},
        "arr[0]": {"type": "calculated", "expression": "1"},
        "off": {"type": "calculated", "expression": "1", "enabled": False},
    }},
    "lookup": {"__rules": {
        "region_name": {"type": "lookup", "lookup_table": "aws_regions", "key_field": "region"},
        "sev_label": {"type": "lookup", "lookup_table": "severity-labels", "key_field": "sev"},
        "sev_label2": {"type": "lookup", "lookup_table": "Severity_Labels", "key_field": "sev_i"},
        "miss": {"type": "lookup", "lookup_table": "nope", "key_field": "region"},
        "miss2": {"type": "lookup", "lookup_table": "aws_regions", "key_field": "missing"},
        "miss3": {"type": "lookup", "lookup_table": "aws_regions", "key_field": "huge"},
    }},
    "conditional": {"__rules": {
        "level": {"type": "conditional", "conditions": [
            {"when": "{{sev_i}} > 5", "then": "crit"}, {"when": "{{sev_i}} > 2", "then": HUGE}], "default": "unk"},
        "level2": {"type": "conditional", "conditions": [{"when": "1 +", "then": "x"}], "conditionalDefault": -0.0},
        "level3": {"type": "conditional", "conditions": "bad"},
        "sev": {"type": "conditional", "conditions": [{"when": "exists(name)", "then": [1, {"a": 2}]}]},
    }},
    "normalize": {"__rules": {
        "ts_iso": {"type": "normalize", "source_field": "ts", "format": "iso8601"},
        "ep_ms": {"type": "normalize", "source_field": "epoch_ms", "format": "iso8601"},
        "low": {"type": "normalize", "source_field": "name", "format": "lowercase"},
        "up": {"type": "normalize", "sourceField": "name", "normalizeFormat": "UPPERCASE"},
        "ws": {"type": "normalize", "source_field": "ws", "format": "trim"},
        "bigtr": {"type": "normalize", "source_field": "huge", "format": "trim"},
        "bad": {"type": "normalize", "source_field": "name", "format": "iso8601"},
        "nope": {"type": "normalize", "source_field": "missing", "format": "trim"},
    }},
    "mixed": {"src_copy": "{{msg}}",
              "__computed": {"comp": {"expression": "concat({{name}}, {{huge}})"}},
              "__rules": {"msg": {"type": "calculated", "expression": "'overwritten'"},
                          "big": {"type": "calculated", "expression": "{{big}} + 1"}},
              "advanced_fields": [
                  {"mode": "regex_extract", "output_field": "src_ip", "source_path": "$.msg",
                   "pattern": r"src=(\d+\.\d+\.\d+\.\d+)", "group": 1},
                  {"mode": "regex_extract", "output_field": "user", "source_path": "$.msg", "pattern": r"user=(\w+)",
                   "group": 1},
                  {"mode": "regex_extract", "output_field": "nomatch", "source_path": "$.msg", "pattern": r"zz(\d)",
                   "group": 1, "default_value": HUGE},
                  {"mode": "regex_extract", "output_field": "tail", "source_path": "$.huge", "pattern": r"(\d{3})$",
                   "group": 1},
                  {"mode": "regex_extract", "output_field": "named", "source_path": "$.msg",
                   "pattern": r"dst=(?P<ip>[\d.]+)", "group": "ip"},
              ]},
}

MAPPINGS = {
    "basic_with_rules": {"x": "$.msg", "big": "$.big", "deep": "$.a.b.c[2]", "transform_rules": [
        {"rule_id": "r1", "mode": "regex_extract", "output_field": "ip", "source_path": "$.msg",
         "pattern": r"src=([\d.]+)", "group": 1},
        {"rule_id": "r2", "mode": "regex_extract", "output_field": "x", "source_path": "$.msg",
         "pattern": r"action=(\w+)", "group": 1},
        {"rule_id": "r3", "mode": "regex_extract", "output_field": "huge_tail", "source_path": "$.huge",
         "pattern": r"(\d{4})$", "group": 1},
        {"rule_id": "r4", "mode": "regex_extract", "output_field": "dflt", "source_path": "$.nope", "pattern": "(.)",
         "group": 1, "default_value": HUGE},
    ]},
    "full_event_regex": {"mapping_mode": "full_event_regex", "preserve_source_fields": False, "regex_rules": [
        {"output_field": "user", "source_path": "$.msg", "pattern": r"user=(\S+)", "capture_group": 1},
        {"output_field": "num", "source_path": "$.huge", "pattern": r"^(\d+)$", "capture_group": 1},
        {"output_field": "role", "source_path": "$.roles", "pattern": "(sys_admin|executive)", "capture_group": 1},
        {"output_field": "nope", "source_path": "$.missing", "pattern": "(.)", "capture_group": 1,
         "default_value": -0.0},
    ]},
    "full_event_regex_preserve": {"mapping_mode": "full_event_regex", "preserve_source_fields": True, "regex_rules": [
        {"output_field": "name", "source_path": "$.name", "pattern": "(漢字)", "capture_group": 1},
        {"output_field": "g9", "source_path": "$.name", "pattern": "(a)", "capture_group": 9, "default_value": HUGE},
    ]},
}


def _canon(value: Any) -> Any:
    """Type-strict comparison key: keeps int/float/bool apart, float bits, dict key order."""

    if value is None or type(value) in (bool, int, str):
        return (type(value).__name__, value)
    if type(value) is float:
        return ("float", repr(value))
    if isinstance(value, dict):
        return ("dict", [(_canon(k), _canon(v)) for k, v in value.items()])
    if isinstance(value, (list, tuple)):
        return ("seq", [_canon(v) for v in value])
    return ("other", repr(value))


def _outcome(fn: Any, *args: Any, **kwargs: Any) -> tuple[Any, ...]:
    try:
        return ("ok", fn(*copy.deepcopy(args), **kwargs))
    except Exception as exc:  # noqa: BLE001
        return ("err", type(exc).__name__, str(exc))


CALCULATED_CASES = [
    ('{{big}} + 1', ('ok', 9007199254740994)),
    ('{{huge}} * {{huge}}', ('ok', "1208925819614629174706183' * '1208925819614629174706183")),
    ('{{neghuge}} - 1', ('ok', -1208925819614629174706184)),
    ('{{i64max}} + 1', ('ok', 9223372036854775808)),
    ('{{i64min}} - 1', ('ok', -9223372036854775809)),
    ('{{huge}} / 3', ('ok', 4.029752732048764e+23)),
    ('{{big}} / 2', ('ok', 4503599627370496.0)),
    ('{{huge}} % 7', ('ok', 4)),
    ('{{f}} + 0.2', ('ok', 0.30000000000000004)),
    ('{{neg0}} * 1', ('ok', -0.0)),
    ('-{{neg0}}', ('ok', 0.0)),
    ('{{inf}} - {{inf}}', ('ok', "inf' - 'inf")),
    ('{{nan}} == {{nan}}', ('ok', "nan' == 'nan")),
    ('{{fbig}} * 10', ('ok', INF)),
    ('1 / 0', ('err', 'ExpressionEvaluationError', 'Division by zero')),
    ('{{zero}} % 0', ('err', 'ExpressionEvaluationError', 'Division by zero')),
    ('7 % -3', ('ok', -2)),
    ('-7 % 3', ('ok', 2)),
    ('7.5 % 2', ('ok', 1.5)),
    ('10 / 4', ('ok', 2.5)),
    ('10 / 5', ('ok', 2)),
    ("concat({{name}}, '-', {{big}})", ('ok', 'Ünïcødé naïve 漢字 🙂-9007199254740993')),
    ('concat({{huge}}, {{f}}, {{neg0}}, {{inf}}, {{nan}}, {{none}}, {{t}})', ('ok', '12089258196146291747061830.1-0.0infnanTrue')),
    ('upper({{name}})', ('ok', 'ÜNÏCØDÉ NAÏVE 漢字 🙂')),
    ("lower('ÀÉÎ ß')", ('ok', 'àéî ß')),
    ("upper('ß')", ('ok', 'SS')),
    ("coalesce({{none}}, {{empty}}, 'fb')", ('ok', 'fb')),
    ('coalesce({{missing}}, {{huge}})', ('ok', '1208925819614629174706183')),
    ("concat({{a.b.c}}, '|')", ('ok', "[1, {'d': 'deep'}, [9007199254740993, [1208925819614629174706183, -0.0]]]|")),
    ('{{num_s}} + 1', ('ok', 43)),
    ('{{name}} - 1', ('err', 'ExpressionEvaluationError', "Operand 'Ünïcødé naïve 漢字 🙂' is not numeric")),
    ('{{none}} + 1', ('ok', '1')),
    ('{{missing}} + 1', ('ok', '1')),
    ("{{sev_i}} >= 3 && {{sev}} == '3'", ('ok', "3' >= 3 && '3' == '3")),
    ("{{sev_i}} === '3'", ('ok', "3' === '3")),
    ("{{sev_i}} == '3'", ('ok', "3' == '3")),
    ("{{sev_i}} > 2 ? 'high' : 'low'", ('ok', "3' > 2 ? 'high' : 'low")),
    ("{{none}} || 'dflt'", ('ok', "' || 'dflt")),
    ("roles.includes('sys_admin')", ('ok', True)),
    ("name.includes('漢')", ('ok', True)),
    ("missing.includes('x')", ('ok', False)),
    ('a.b.c', ('ok', [
            1,
            {
                'd': 'deep',
            },
            [BIG, [HUGE, -0.0]],
        ])),
    ("'it\\'s' + 'x'", ('ok', "it'sx")),
    ("'10' < '9'", ('ok', False)),
    ("1 < 'a'", ('ok', False)),
    ('1 +', ('err', 'ExpressionEvaluationError', 'Malformed expression: unexpected end')),
    ('(1', ('err', 'ExpressionEvaluationError', "Malformed expression: expected ')'")),
    ('@foo', ('err', 'ExpressionEvaluationError', "Unsupported token '@foo'")),
    ('', ('err', 'ExpressionEvaluationError', 'Empty expression')),
    ('{{huge}} == 1208925819614629174706183', ('ok', True)),
    ('{{epoch_ms}} / 1000', ('ok', 1700000000.123)),
    ("'' + {{huge}}", ('ok', "' + '1208925819614629174706183")),
    ("'' + {{neg0}}", ('ok', "' + '-0.0")),
    ("'' + {{a}}", ('ok', "{'b': {'c': [1, {'d': 'deep'}, [9007199254740993, [1208925819614629174706183, -0.0]]]}}")),
    ("'' + {{arr}}", ('ok', "[10, 'x', None, {'y': [1, 2, 3]}, []]")),
    ("upper({{name}}) == 'X' ? 1 : 2", ('ok', 2)),
    ('((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((((1))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))))', ('err', 'RecursionError', 'maximum recursion depth exceeded')),
]

CONDITION_CASES = [
    ('{{sev_i}} > 2', ('err', 'ExpressionEvaluationError', "Unsupported token '{{sev_i}} > 2'")),
    ('exists(name)', ('err', 'ExpressionEvaluationError', "Unsupported function 'exists'")),
    ('name exists', ('err', 'ExpressionEvaluationError', "Unexpected token 'exists'")),
    ('!missing', ('ok', True)),
    ('{{nan}}', ('err', 'ExpressionEvaluationError', "Unsupported token '{{nan}}'")),
    ('{{huge}} > {{big}}', ('err', 'ExpressionEvaluationError', "Unsupported token '{{huge}} > {{big}}'")),
    ('1 +', ('err', 'ExpressionEvaluationError', 'Malformed expression: unexpected end')),
    ('{{neg0}}', ('err', 'ExpressionEvaluationError', "Unsupported token '{{neg0}}'")),
    ('sev === 3', ('ok', True)),
]

PATH_CASES = [
    ('a.b.c[1].d', ('ok', None), ('ok', False)),
    ('a.b.c[2][1][0]', ('ok', None), ('ok', False)),
    ('a.b.c[2][1][1]', ('ok', None), ('ok', False)),
    ('a.b.c[-1]', ('ok', None), ('ok', False)),
    ('a.b.c[9]', ('ok', None), ('ok', False)),
    ('arr[3].y[2]', ('ok', None), ('ok', False)),
    ('arr[2]', ('ok', None), ('ok', False)),
    ('missing', ('ok', None), ('ok', False)),
    ('missing.x', ('ok', None), ('ok', False)),
    ('a..b', ('ok', None), ('ok', False)),
    ('', ('ok', None), ('ok', False)),
    ('huge', ('ok', HUGE), ('ok', True)),
    ('nan', ('ok', NAN), ('ok', True)),
    ('neg0', ('ok', -0.0), ('ok', True)),
    ('none', ('ok', None), ('ok', True)),
    ('name', ('ok', 'Ünïcødé naïve 漢字 🙂'), ('ok', True)),
    ('arr[x]', ('ok', None), ('ok', False)),
]

SANITIZED_EVENT = {
    'name': 'Ünïcødé naïve 漢字 🙂',
    'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
    'big': BIG,
    'huge': HUGE,
    'neghuge': -HUGE,
    'i64max': 9223372036854775807,
    'i64min': -9223372036854775808,
    'f': 0.1,
    'neg0': -0.0,
    'inf': INF,
    'nan': NAN,
    'fbig': 1e+308,
    'zero': 0,
    't': True,
    'none': None,
    'empty': '',
    'ws': '  padded  ',
    'num_s': '42',
    'region': 'us-east-1',
    'sev': '3',
    'sev_i': 3,
    'ts': '2024-02-29T23:59:59.123456+09:00',
    'epoch_ms': 1700000000123,
    'a': {
        'b': {
            'c': [
                1,
                {
                    'd': 'deep',
                },
                [BIG, [HUGE, -0.0]],
            ],
        },
    },
    'arr': [
        10,
        'x',
        None,
        {
            'y': [1, 2, 3],
        },
        [],
    ],
    'roles': ['executive', 'sys_admin'],
    '_internal': 'x',
    'nested': {
        '_hidden': 1,
        'keep': [
            {
                'ok': 2,
            },
        ],
    },
}

ENRICHMENT_CASES = [
    ('static', 'KEEP_EXISTING', ('ok', {
            'name': 'Ünïcødé naïve 漢字 🙂',
            'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
            'big': BIG,
            'huge': HUGE,
            'neghuge': -HUGE,
            'i64max': 9223372036854775807,
            'i64min': -9223372036854775808,
            'f': 0.1,
            'neg0': -0.0,
            'inf': INF,
            'nan': NAN,
            'fbig': 1e+308,
            'zero': 0,
            't': True,
            'none': None,
            'empty': '',
            'ws': '  padded  ',
            'num_s': '42',
            'region': 'us-east-1',
            'sev': '3',
            'sev_i': 3,
            'ts': '2024-02-29T23:59:59.123456+09:00',
            'epoch_ms': 1700000000123,
            'a': {
                'b': {
                    'c': [
                        1,
                        {
                            'd': 'deep',
                        },
                        [BIG, [HUGE, -0.0]],
                    ],
                },
            },
            'arr': [
                10,
                'x',
                None,
                {
                    'y': [1, 2, 3],
                },
                [],
            ],
            'roles': ['executive', 'sys_admin'],
            '_internal': 'x',
            'nested': {
                '_hidden': 1,
                'keep': [
                    {
                        'ok': 2,
                    },
                ],
            },
            'static_a': 'v',
            'new_big': HUGE,
            'nan_v': NAN,
            'tmpl': '{{name}}',
            'list_v': [1, [2, [3]]],
        }, [], [])),
    ('static', 'OVERRIDE', ('ok', {
            'name': 'Ünïcødé naïve 漢字 🙂',
            'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
            'big': 1,
            'huge': HUGE,
            'neghuge': -HUGE,
            'i64max': 9223372036854775807,
            'i64min': -9223372036854775808,
            'f': -0.0,
            'neg0': -0.0,
            'inf': INF,
            'nan': NAN,
            'fbig': 1e+308,
            'zero': 0,
            't': True,
            'none': None,
            'empty': '',
            'ws': '  padded  ',
            'num_s': '42',
            'region': 'us-east-1',
            'sev': '3',
            'sev_i': 3,
            'ts': '2024-02-29T23:59:59.123456+09:00',
            'epoch_ms': 1700000000123,
            'a': {
                'b': {
                    'c': [
                        1,
                        {
                            'd': 'deep',
                        },
                        [BIG, [HUGE, -0.0]],
                    ],
                },
            },
            'arr': [
                10,
                'x',
                None,
                {
                    'y': [1, 2, 3],
                },
                [],
            ],
            'roles': ['executive', 'sys_admin'],
            '_internal': 'x',
            'nested': {
                '_hidden': 1,
                'keep': [
                    {
                        'ok': 2,
                    },
                ],
            },
            'static_a': 'v',
            'new_big': HUGE,
            'nan_v': NAN,
            'tmpl': '{{name}}',
            'list_v': [1, [2, [3]]],
        }, [], [])),
    ('static', 'ERROR_ON_CONFLICT', ('err', 'EnrichmentError', "Enrichment field 'big' conflicts with existing event field (override_policy=ERROR_ON_CONFLICT)")),
    ('calculated', 'KEEP_EXISTING', ('ok', {
            'name': 'Ünïcødé naïve 漢字 🙂',
            'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
            'big': BIG,
            'huge': HUGE,
            'neghuge': -HUGE,
            'i64max': 9223372036854775807,
            'i64min': -9223372036854775808,
            'f': 0.1,
            'neg0': -0.0,
            'inf': INF,
            'nan': NAN,
            'fbig': 1e+308,
            'zero': 0,
            't': True,
            'none': None,
            'empty': '',
            'ws': '  padded  ',
            'num_s': '42',
            'region': 'us-east-1',
            'sev': '3',
            'sev_i': 3,
            'ts': '2024-02-29T23:59:59.123456+09:00',
            'epoch_ms': 1700000000123,
            'a': {
                'b': {
                    'c': [
                        1,
                        {
                            'd': 'deep',
                        },
                        [BIG, [HUGE, -0.0]],
                    ],
                    'new': 0.30000000000000004,
                },
            },
            'arr': [
                10,
                'x',
                None,
                {
                    'y': [1, 2, 3],
                },
                [],
            ],
            'roles': ['executive', 'sys_admin'],
            '_internal': 'x',
            'nested': {
                '_hidden': 1,
                'keep': [
                    {
                        'ok': 2,
                    },
                ],
            },
            'calc1': 9007199254740994,
            'calc2': 2417851639229258349412366,
        }, [
            {
                'code': 'calculated_expression_failed',
                'message': 'Division by zero',
                'rule_type': 'calculated',
                'target_field': 'calc3',
            },
            {
                'code': 'calculated_expression_failed',
                'message': 'Malformed expression: unexpected end',
                'rule_type': 'calculated',
                'target_field': 'calc4',
            },
            {
                'code': 'invalid_field_path',
                'message': "Could not write calculated field 'arr[0]'",
                'rule_type': 'calculated',
                'target_field': 'arr[0]',
            },
        ], [])),
    ('calculated', 'OVERRIDE', ('ok', {
            'name': 'ÜNÏCØDÉ NAÏVE 漢字 🙂',
            'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
            'big': BIG,
            'huge': HUGE,
            'neghuge': -HUGE,
            'i64max': 9223372036854775807,
            'i64min': -9223372036854775808,
            'f': 0.1,
            'neg0': -0.0,
            'inf': INF,
            'nan': NAN,
            'fbig': 1e+308,
            'zero': 0,
            't': True,
            'none': None,
            'empty': '',
            'ws': '  padded  ',
            'num_s': '42',
            'region': 'us-east-1',
            'sev': '3',
            'sev_i': 3,
            'ts': '2024-02-29T23:59:59.123456+09:00',
            'epoch_ms': 1700000000123,
            'a': {
                'b': {
                    'c': [
                        1,
                        {
                            'd': 'deep',
                        },
                        [BIG, [HUGE, -0.0]],
                    ],
                    'new': 0.30000000000000004,
                },
            },
            'arr': [
                10,
                'x',
                None,
                {
                    'y': [1, 2, 3],
                },
                [],
            ],
            'roles': ['executive', 'sys_admin'],
            '_internal': 'x',
            'nested': {
                '_hidden': 1,
                'keep': [
                    {
                        'ok': 2,
                    },
                ],
            },
            'calc1': 9007199254740994,
            'calc2': 2417851639229258349412366,
        }, [
            {
                'code': 'calculated_expression_failed',
                'message': 'Division by zero',
                'rule_type': 'calculated',
                'target_field': 'calc3',
            },
            {
                'code': 'calculated_expression_failed',
                'message': 'Malformed expression: unexpected end',
                'rule_type': 'calculated',
                'target_field': 'calc4',
            },
            {
                'code': 'invalid_field_path',
                'message': "Could not write calculated field 'arr[0]'",
                'rule_type': 'calculated',
                'target_field': 'arr[0]',
            },
        ], [])),
    ('calculated', 'ERROR_ON_CONFLICT', ('err', 'EnrichmentError', "Enrichment field 'name' conflicts with existing event field (override_policy=ERROR_ON_CONFLICT)")),
    ('lookup', 'KEEP_EXISTING', ('ok', {
            'name': 'Ünïcødé naïve 漢字 🙂',
            'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
            'big': BIG,
            'huge': HUGE,
            'neghuge': -HUGE,
            'i64max': 9223372036854775807,
            'i64min': -9223372036854775808,
            'f': 0.1,
            'neg0': -0.0,
            'inf': INF,
            'nan': NAN,
            'fbig': 1e+308,
            'zero': 0,
            't': True,
            'none': None,
            'empty': '',
            'ws': '  padded  ',
            'num_s': '42',
            'region': 'us-east-1',
            'sev': '3',
            'sev_i': 3,
            'ts': '2024-02-29T23:59:59.123456+09:00',
            'epoch_ms': 1700000000123,
            'a': {
                'b': {
                    'c': [
                        1,
                        {
                            'd': 'deep',
                        },
                        [BIG, [HUGE, -0.0]],
                    ],
                },
            },
            'arr': [
                10,
                'x',
                None,
                {
                    'y': [1, 2, 3],
                },
                [],
            ],
            'roles': ['executive', 'sys_admin'],
            '_internal': 'x',
            'nested': {
                '_hidden': 1,
                'keep': [
                    {
                        'ok': 2,
                    },
                ],
            },
            'region_name': 'US East (N. Virginia)',
            'sev_label': 'high',
            'sev_label2': 'high',
        }, [
            {
                'code': 'lookup_miss',
                'message': "No lookup value for key 'us-east-1' in table 'nope'",
                'rule_type': 'lookup',
                'target_field': 'miss',
            },
            {
                'code': 'lookup_key_missing',
                'message': "Lookup key field 'missing' is missing on event",
                'rule_type': 'lookup',
                'target_field': 'miss2',
            },
            {
                'code': 'lookup_miss',
                'message': "No lookup value for key 1208925819614629174706183 in table 'aws_regions'",
                'rule_type': 'lookup',
                'target_field': 'miss3',
            },
        ], [])),
    ('lookup', 'OVERRIDE', ('ok', {
            'name': 'Ünïcødé naïve 漢字 🙂',
            'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
            'big': BIG,
            'huge': HUGE,
            'neghuge': -HUGE,
            'i64max': 9223372036854775807,
            'i64min': -9223372036854775808,
            'f': 0.1,
            'neg0': -0.0,
            'inf': INF,
            'nan': NAN,
            'fbig': 1e+308,
            'zero': 0,
            't': True,
            'none': None,
            'empty': '',
            'ws': '  padded  ',
            'num_s': '42',
            'region': 'us-east-1',
            'sev': '3',
            'sev_i': 3,
            'ts': '2024-02-29T23:59:59.123456+09:00',
            'epoch_ms': 1700000000123,
            'a': {
                'b': {
                    'c': [
                        1,
                        {
                            'd': 'deep',
                        },
                        [BIG, [HUGE, -0.0]],
                    ],
                },
            },
            'arr': [
                10,
                'x',
                None,
                {
                    'y': [1, 2, 3],
                },
                [],
            ],
            'roles': ['executive', 'sys_admin'],
            '_internal': 'x',
            'nested': {
                '_hidden': 1,
                'keep': [
                    {
                        'ok': 2,
                    },
                ],
            },
            'region_name': 'US East (N. Virginia)',
            'sev_label': 'high',
            'sev_label2': 'high',
        }, [
            {
                'code': 'lookup_miss',
                'message': "No lookup value for key 'us-east-1' in table 'nope'",
                'rule_type': 'lookup',
                'target_field': 'miss',
            },
            {
                'code': 'lookup_key_missing',
                'message': "Lookup key field 'missing' is missing on event",
                'rule_type': 'lookup',
                'target_field': 'miss2',
            },
            {
                'code': 'lookup_miss',
                'message': "No lookup value for key 1208925819614629174706183 in table 'aws_regions'",
                'rule_type': 'lookup',
                'target_field': 'miss3',
            },
        ], [])),
    ('lookup', 'ERROR_ON_CONFLICT', ('ok', {
            'name': 'Ünïcødé naïve 漢字 🙂',
            'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
            'big': BIG,
            'huge': HUGE,
            'neghuge': -HUGE,
            'i64max': 9223372036854775807,
            'i64min': -9223372036854775808,
            'f': 0.1,
            'neg0': -0.0,
            'inf': INF,
            'nan': NAN,
            'fbig': 1e+308,
            'zero': 0,
            't': True,
            'none': None,
            'empty': '',
            'ws': '  padded  ',
            'num_s': '42',
            'region': 'us-east-1',
            'sev': '3',
            'sev_i': 3,
            'ts': '2024-02-29T23:59:59.123456+09:00',
            'epoch_ms': 1700000000123,
            'a': {
                'b': {
                    'c': [
                        1,
                        {
                            'd': 'deep',
                        },
                        [BIG, [HUGE, -0.0]],
                    ],
                },
            },
            'arr': [
                10,
                'x',
                None,
                {
                    'y': [1, 2, 3],
                },
                [],
            ],
            'roles': ['executive', 'sys_admin'],
            '_internal': 'x',
            'nested': {
                '_hidden': 1,
                'keep': [
                    {
                        'ok': 2,
                    },
                ],
            },
            'region_name': 'US East (N. Virginia)',
            'sev_label': 'high',
            'sev_label2': 'high',
        }, [
            {
                'code': 'lookup_miss',
                'message': "No lookup value for key 'us-east-1' in table 'nope'",
                'rule_type': 'lookup',
                'target_field': 'miss',
            },
            {
                'code': 'lookup_key_missing',
                'message': "Lookup key field 'missing' is missing on event",
                'rule_type': 'lookup',
                'target_field': 'miss2',
            },
            {
                'code': 'lookup_miss',
                'message': "No lookup value for key 1208925819614629174706183 in table 'aws_regions'",
                'rule_type': 'lookup',
                'target_field': 'miss3',
            },
        ], [])),
    ('conditional', 'KEEP_EXISTING', ('ok', {
            'name': 'Ünïcødé naïve 漢字 🙂',
            'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
            'big': BIG,
            'huge': HUGE,
            'neghuge': -HUGE,
            'i64max': 9223372036854775807,
            'i64min': -9223372036854775808,
            'f': 0.1,
            'neg0': -0.0,
            'inf': INF,
            'nan': NAN,
            'fbig': 1e+308,
            'zero': 0,
            't': True,
            'none': None,
            'empty': '',
            'ws': '  padded  ',
            'num_s': '42',
            'region': 'us-east-1',
            'sev': '3',
            'sev_i': 3,
            'ts': '2024-02-29T23:59:59.123456+09:00',
            'epoch_ms': 1700000000123,
            'a': {
                'b': {
                    'c': [
                        1,
                        {
                            'd': 'deep',
                        },
                        [BIG, [HUGE, -0.0]],
                    ],
                },
            },
            'arr': [
                10,
                'x',
                None,
                {
                    'y': [1, 2, 3],
                },
                [],
            ],
            'roles': ['executive', 'sys_admin'],
            '_internal': 'x',
            'nested': {
                '_hidden': 1,
                'keep': [
                    {
                        'ok': 2,
                    },
                ],
            },
            'level': 'unk',
            'level2': '',
        }, [
            {
                'code': 'conditional_invalid',
                'message': "Unrecognized condition syntax: '1 +' (Malformed expression: unexpected end)",
                'rule_type': 'conditional',
                'target_field': 'level2',
            },
            {
                'code': 'conditional_invalid',
                'message': 'No condition matched and default is empty',
                'rule_type': 'conditional',
                'target_field': 'level2',
            },
            {
                'code': 'conditional_invalid',
                'message': 'Conditional rule requires conditions list',
                'rule_type': 'conditional',
                'target_field': 'level3',
            },
        ], [])),
    ('conditional', 'OVERRIDE', ('ok', {
            'name': 'Ünïcødé naïve 漢字 🙂',
            'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
            'big': BIG,
            'huge': HUGE,
            'neghuge': -HUGE,
            'i64max': 9223372036854775807,
            'i64min': -9223372036854775808,
            'f': 0.1,
            'neg0': -0.0,
            'inf': INF,
            'nan': NAN,
            'fbig': 1e+308,
            'zero': 0,
            't': True,
            'none': None,
            'empty': '',
            'ws': '  padded  ',
            'num_s': '42',
            'region': 'us-east-1',
            'sev': '',
            'sev_i': 3,
            'ts': '2024-02-29T23:59:59.123456+09:00',
            'epoch_ms': 1700000000123,
            'a': {
                'b': {
                    'c': [
                        1,
                        {
                            'd': 'deep',
                        },
                        [BIG, [HUGE, -0.0]],
                    ],
                },
            },
            'arr': [
                10,
                'x',
                None,
                {
                    'y': [1, 2, 3],
                },
                [],
            ],
            'roles': ['executive', 'sys_admin'],
            '_internal': 'x',
            'nested': {
                '_hidden': 1,
                'keep': [
                    {
                        'ok': 2,
                    },
                ],
            },
            'level': 'unk',
            'level2': '',
        }, [
            {
                'code': 'conditional_invalid',
                'message': "Unrecognized condition syntax: '1 +' (Malformed expression: unexpected end)",
                'rule_type': 'conditional',
                'target_field': 'level2',
            },
            {
                'code': 'conditional_invalid',
                'message': 'No condition matched and default is empty',
                'rule_type': 'conditional',
                'target_field': 'level2',
            },
            {
                'code': 'conditional_invalid',
                'message': 'Conditional rule requires conditions list',
                'rule_type': 'conditional',
                'target_field': 'level3',
            },
            {
                'code': 'conditional_invalid',
                'message': "Unrecognized condition syntax: 'exists(name)' (Unsupported function 'exists')",
                'rule_type': 'conditional',
                'target_field': 'sev',
            },
            {
                'code': 'conditional_invalid',
                'message': 'No condition matched and default is empty',
                'rule_type': 'conditional',
                'target_field': 'sev',
            },
        ], [])),
    ('conditional', 'ERROR_ON_CONFLICT', ('err', 'EnrichmentError', "Enrichment field 'sev' conflicts with existing event field (override_policy=ERROR_ON_CONFLICT)")),
    ('normalize', 'KEEP_EXISTING', ('ok', {
            'name': 'Ünïcødé naïve 漢字 🙂',
            'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
            'big': BIG,
            'huge': HUGE,
            'neghuge': -HUGE,
            'i64max': 9223372036854775807,
            'i64min': -9223372036854775808,
            'f': 0.1,
            'neg0': -0.0,
            'inf': INF,
            'nan': NAN,
            'fbig': 1e+308,
            'zero': 0,
            't': True,
            'none': None,
            'empty': '',
            'ws': '  padded  ',
            'num_s': '42',
            'region': 'us-east-1',
            'sev': '3',
            'sev_i': 3,
            'ts': '2024-02-29T23:59:59.123456+09:00',
            'epoch_ms': 1700000000123,
            'a': {
                'b': {
                    'c': [
                        1,
                        {
                            'd': 'deep',
                        },
                        [BIG, [HUGE, -0.0]],
                    ],
                },
            },
            'arr': [
                10,
                'x',
                None,
                {
                    'y': [1, 2, 3],
                },
                [],
            ],
            'roles': ['executive', 'sys_admin'],
            '_internal': 'x',
            'nested': {
                '_hidden': 1,
                'keep': [
                    {
                        'ok': 2,
                    },
                ],
            },
            'ts_iso': '2024-02-29T14:59:59.123456Z',
            'low': 'ünïcødé naïve 漢字 🙂',
            'up': 'ÜNÏCØDÉ NAÏVE 漢字 🙂',
            'bigtr': '1208925819614629174706183',
            'nope': '',
        }, [
            {
                'code': 'normalize_failed',
                'message': 'year 55840 is out of range',
                'rule_type': 'normalize',
                'target_field': 'ep_ms',
            },
            {
                'code': 'normalize_failed',
                'message': "Invalid isoformat string: 'Ünïcødé naïve 漢字 🙂'",
                'rule_type': 'normalize',
                'target_field': 'bad',
            },
        ], [])),
    ('normalize', 'OVERRIDE', ('ok', {
            'name': 'Ünïcødé naïve 漢字 🙂',
            'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
            'big': BIG,
            'huge': HUGE,
            'neghuge': -HUGE,
            'i64max': 9223372036854775807,
            'i64min': -9223372036854775808,
            'f': 0.1,
            'neg0': -0.0,
            'inf': INF,
            'nan': NAN,
            'fbig': 1e+308,
            'zero': 0,
            't': True,
            'none': None,
            'empty': '',
            'ws': 'padded',
            'num_s': '42',
            'region': 'us-east-1',
            'sev': '3',
            'sev_i': 3,
            'ts': '2024-02-29T23:59:59.123456+09:00',
            'epoch_ms': 1700000000123,
            'a': {
                'b': {
                    'c': [
                        1,
                        {
                            'd': 'deep',
                        },
                        [BIG, [HUGE, -0.0]],
                    ],
                },
            },
            'arr': [
                10,
                'x',
                None,
                {
                    'y': [1, 2, 3],
                },
                [],
            ],
            'roles': ['executive', 'sys_admin'],
            '_internal': 'x',
            'nested': {
                '_hidden': 1,
                'keep': [
                    {
                        'ok': 2,
                    },
                ],
            },
            'ts_iso': '2024-02-29T14:59:59.123456Z',
            'low': 'ünïcødé naïve 漢字 🙂',
            'up': 'ÜNÏCØDÉ NAÏVE 漢字 🙂',
            'bigtr': '1208925819614629174706183',
            'nope': '',
        }, [
            {
                'code': 'normalize_failed',
                'message': 'year 55840 is out of range',
                'rule_type': 'normalize',
                'target_field': 'ep_ms',
            },
            {
                'code': 'normalize_failed',
                'message': "Invalid isoformat string: 'Ünïcødé naïve 漢字 🙂'",
                'rule_type': 'normalize',
                'target_field': 'bad',
            },
        ], [])),
    ('normalize', 'ERROR_ON_CONFLICT', ('err', 'EnrichmentError', "Enrichment field 'ws' conflicts with existing event field (override_policy=ERROR_ON_CONFLICT)")),
    ('mixed', 'KEEP_EXISTING', ('ok', {
            'name': 'Ünïcødé naïve 漢字 🙂',
            'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
            'big': BIG,
            'huge': HUGE,
            'neghuge': -HUGE,
            'i64max': 9223372036854775807,
            'i64min': -9223372036854775808,
            'f': 0.1,
            'neg0': -0.0,
            'inf': INF,
            'nan': NAN,
            'fbig': 1e+308,
            'zero': 0,
            't': True,
            'none': None,
            'empty': '',
            'ws': '  padded  ',
            'num_s': '42',
            'region': 'us-east-1',
            'sev': '3',
            'sev_i': 3,
            'ts': '2024-02-29T23:59:59.123456+09:00',
            'epoch_ms': 1700000000123,
            'a': {
                'b': {
                    'c': [
                        1,
                        {
                            'd': 'deep',
                        },
                        [BIG, [HUGE, -0.0]],
                    ],
                },
            },
            'arr': [
                10,
                'x',
                None,
                {
                    'y': [1, 2, 3],
                },
                [],
            ],
            'roles': ['executive', 'sys_admin'],
            '_internal': 'x',
            'nested': {
                '_hidden': 1,
                'keep': [
                    {
                        'ok': 2,
                    },
                ],
            },
            'src_copy': '{{msg}}',
            'comp': 'Ünïcødé naïve 漢字 🙂1208925819614629174706183',
            'src_ip': '10.0.0.1',
            'user': 'joé',
            'nomatch': HUGE,
            'tail': '183',
        }, [
            {
                'code': 'transform_default_used',
                'message': 'nomatch: regex did not match; used default.',
                'rule_type': 'regex_extract',
                'target_field': 'nomatch',
            },
        ], [
            {
                'rule_id': None,
                'output_field': 'named',
                'error_code': 'REGEX_GROUP_INVALID',
                'error_message': 'named: capture group must be a positive integer.',
                'sample_value': None,
            },
        ])),
    ('mixed', 'OVERRIDE', ('ok', {
            'name': 'Ünïcødé naïve 漢字 🙂',
            'msg': 'overwritten',
            'big': 9007199254740994,
            'huge': HUGE,
            'neghuge': -HUGE,
            'i64max': 9223372036854775807,
            'i64min': -9223372036854775808,
            'f': 0.1,
            'neg0': -0.0,
            'inf': INF,
            'nan': NAN,
            'fbig': 1e+308,
            'zero': 0,
            't': True,
            'none': None,
            'empty': '',
            'ws': '  padded  ',
            'num_s': '42',
            'region': 'us-east-1',
            'sev': '3',
            'sev_i': 3,
            'ts': '2024-02-29T23:59:59.123456+09:00',
            'epoch_ms': 1700000000123,
            'a': {
                'b': {
                    'c': [
                        1,
                        {
                            'd': 'deep',
                        },
                        [BIG, [HUGE, -0.0]],
                    ],
                },
            },
            'arr': [
                10,
                'x',
                None,
                {
                    'y': [1, 2, 3],
                },
                [],
            ],
            'roles': ['executive', 'sys_admin'],
            '_internal': 'x',
            'nested': {
                '_hidden': 1,
                'keep': [
                    {
                        'ok': 2,
                    },
                ],
            },
            'src_copy': '{{msg}}',
            'comp': 'Ünïcødé naïve 漢字 🙂1208925819614629174706183',
            'nomatch': HUGE,
            'tail': '183',
        }, [
            {
                'code': 'transform_default_used',
                'message': 'nomatch: regex did not match; used default.',
                'rule_type': 'regex_extract',
                'target_field': 'nomatch',
            },
        ], [
            {
                'rule_id': None,
                'output_field': 'src_ip',
                'error_code': 'REGEX_NO_MATCH',
                'error_message': 'src_ip: regex pattern did not match.',
                'sample_value': None,
            },
            {
                'rule_id': None,
                'output_field': 'user',
                'error_code': 'REGEX_NO_MATCH',
                'error_message': 'user: regex pattern did not match.',
                'sample_value': None,
            },
            {
                'rule_id': None,
                'output_field': 'named',
                'error_code': 'REGEX_GROUP_INVALID',
                'error_message': 'named: capture group must be a positive integer.',
                'sample_value': None,
            },
        ])),
    ('mixed', 'ERROR_ON_CONFLICT', ('err', 'EnrichmentError', "Enrichment field 'msg' conflicts with existing event field (override_policy=ERROR_ON_CONFLICT)")),
]

MAPPINGS = {
    'basic_with_rules': {
        'x': '$.msg',
        'big': '$.big',
        'deep': '$.a.b.c[2]',
        'transform_rules': [
            {
                'rule_id': 'r1',
                'mode': 'regex_extract',
                'output_field': 'ip',
                'source_path': '$.msg',
                'pattern': 'src=([\\d.]+)',
                'group': 1,
            },
            {
                'rule_id': 'r2',
                'mode': 'regex_extract',
                'output_field': 'x',
                'source_path': '$.msg',
                'pattern': 'action=(\\w+)',
                'group': 1,
            },
            {
                'rule_id': 'r3',
                'mode': 'regex_extract',
                'output_field': 'huge_tail',
                'source_path': '$.huge',
                'pattern': '(\\d{4})$',
                'group': 1,
            },
            {
                'rule_id': 'r4',
                'mode': 'regex_extract',
                'output_field': 'dflt',
                'source_path': '$.nope',
                'pattern': '(.)',
                'group': 1,
                'default_value': HUGE,
            },
        ],
    },
    'full_event_regex': {
        'mapping_mode': 'full_event_regex',
        'preserve_source_fields': False,
        'regex_rules': [
            {
                'output_field': 'user',
                'source_path': '$.msg',
                'pattern': 'user=(\\S+)',
                'capture_group': 1,
            },
            {
                'output_field': 'num',
                'source_path': '$.huge',
                'pattern': '^(\\d+)$',
                'capture_group': 1,
            },
            {
                'output_field': 'role',
                'source_path': '$.roles',
                'pattern': '(sys_admin|executive)',
                'capture_group': 1,
            },
            {
                'output_field': 'nope',
                'source_path': '$.missing',
                'pattern': '(.)',
                'capture_group': 1,
                'default_value': -0.0,
            },
        ],
    },
    'full_event_regex_preserve': {
        'mapping_mode': 'full_event_regex',
        'preserve_source_fields': True,
        'regex_rules': [
            {
                'output_field': 'name',
                'source_path': '$.name',
                'pattern': '(漢字)',
                'capture_group': 1,
            },
            {
                'output_field': 'g9',
                'source_path': '$.name',
                'pattern': '(a)',
                'capture_group': 9,
                'default_value': HUGE,
            },
        ],
    },
}

MAPPING_CASES = [
    ('basic_with_rules', ('ok', [
            ({
                    'x': 'allow',
                    'big': BIG,
                    'deep': [BIG, [HUGE, -0.0]],
                    'name': 'Ünïcødé naïve 漢字 🙂',
                    'huge': HUGE,
                    'neghuge': -HUGE,
                    'i64max': 9223372036854775807,
                    'i64min': -9223372036854775808,
                    'f': 0.1,
                    'neg0': -0.0,
                    'inf': INF,
                    'nan': NAN,
                    'fbig': 1e+308,
                    'zero': 0,
                    't': True,
                    'none': None,
                    'empty': '',
                    'ws': '  padded  ',
                    'num_s': '42',
                    'region': 'us-east-1',
                    'sev': '3',
                    'sev_i': 3,
                    'ts': '2024-02-29T23:59:59.123456+09:00',
                    'epoch_ms': 1700000000123,
                    'a': {
                        'b': {
                            'c': [
                                1,
                                {
                                    'd': 'deep',
                                },
                            ],
                        },
                    },
                    'arr': [
                        10,
                        'x',
                        None,
                        {
                            'y': [1, 2, 3],
                        },
                        [],
                    ],
                    'roles': ['executive', 'sys_admin'],
                    '_internal': 'x',
                    'nested': {
                        '_hidden': 1,
                        '__dunder': 2,
                        'keep': [
                            {
                                '__x': 1,
                                'ok': 2,
                            },
                        ],
                    },
                    'ip': '10.0.0.1',
                    'huge_tail': '6183',
                    'dflt': HUGE,
                }, [], None),
            ({
                    'x': 'user=z',
                    'big': None,
                    'deep': None,
                    'dflt': HUGE,
                }, [
                    {
                        'rule_id': 'r1',
                        'output_field': 'ip',
                        'error_code': 'REGEX_NO_MATCH',
                        'error_message': 'ip: regex pattern did not match.',
                        'sample_value': None,
                    },
                    {
                        'rule_id': 'r2',
                        'output_field': 'x',
                        'error_code': 'REGEX_NO_MATCH',
                        'error_message': 'x: regex pattern did not match.',
                        'sample_value': None,
                    },
                    {
                        'rule_id': 'r3',
                        'output_field': 'huge_tail',
                        'error_code': 'REGEX_SOURCE_MISSING',
                        'error_message': 'huge_tail: source at $.huge is missing.',
                        'sample_value': None,
                    },
                ], None),
        ])),
    ('full_event_regex', ('ok', [
            ({
                    'user': 'joé',
                    'num': '1208925819614629174706183',
                    'role': 'executive',
                    'nope': -0.0,
                }, [
                    {
                        'rule_id': None,
                        'output_field': '',
                        'error_code': 'MAPPING_FIELD_WARNING',
                        'error_message': 'nope: source missing; used default',
                        'sample_value': None,
                    },
                ], None),
            ({}, [], {
                    'error_code': 'MAPPING_FAILED',
                    'error_message': 'num: source at $.huge is missing',
                }),
        ])),
    ('full_event_regex_preserve', ('ok', [
            ({
                    'name': '漢字',
                    'msg': 'src=10.0.0.1 dst=10.0.0.2 action=allow user=joé',
                    'big': BIG,
                    'huge': HUGE,
                    'neghuge': -HUGE,
                    'i64max': 9223372036854775807,
                    'i64min': -9223372036854775808,
                    'f': 0.1,
                    'neg0': -0.0,
                    'inf': INF,
                    'nan': NAN,
                    'fbig': 1e+308,
                    'zero': 0,
                    't': True,
                    'none': None,
                    'empty': '',
                    'ws': '  padded  ',
                    'num_s': '42',
                    'region': 'us-east-1',
                    'sev': '3',
                    'sev_i': 3,
                    'ts': '2024-02-29T23:59:59.123456+09:00',
                    'epoch_ms': 1700000000123,
                    'a': {
                        'b': {
                            'c': [
                                1,
                                {
                                    'd': 'deep',
                                },
                                [BIG, [HUGE, -0.0]],
                            ],
                        },
                    },
                    'arr': [
                        10,
                        'x',
                        None,
                        {
                            'y': [1, 2, 3],
                        },
                        [],
                    ],
                    'roles': ['executive', 'sys_admin'],
                    '_internal': 'x',
                    'nested': {
                        '_hidden': 1,
                        '__dunder': 2,
                        'keep': [
                            {
                                '__x': 1,
                                'ok': 2,
                            },
                        ],
                    },
                    'g9': HUGE,
                }, [
                    {
                        'rule_id': None,
                        'output_field': '',
                        'error_code': 'MAPPING_FIELD_WARNING',
                        'error_message': 'g9: no match; used default',
                        'sample_value': None,
                    },
                ], None),
            ({}, [], {
                    'error_code': 'MAPPING_FAILED',
                    'error_message': 'name: source at $.name is missing',
                }),
        ])),
]


@pytest.mark.parametrize(("expression", "expected"), CALCULATED_CASES)
def test_calculated_expression_parity(expression: str, expected: tuple[Any, ...]) -> None:
    assert _canon(_outcome(evaluate_calculated_expression, expression, EVENT)) == _canon(expected)


@pytest.mark.parametrize(("condition", "expected"), CONDITION_CASES)
def test_condition_expression_parity(condition: str, expected: tuple[Any, ...]) -> None:
    assert _canon(_outcome(evaluate_condition_expression, condition, EVENT)) == _canon(expected)


@pytest.mark.parametrize(("path", "expected_value", "expected_has"), PATH_CASES)
def test_field_path_parity(path: str, expected_value: tuple[Any, ...], expected_has: tuple[Any, ...]) -> None:
    assert _canon(_outcome(get_field_value, EVENT, path)) == _canon(expected_value)
    assert _canon(_outcome(has_field_value, EVENT, path)) == _canon(expected_has)


def test_sanitize_delivery_event_parity() -> None:
    event = copy.deepcopy(EVENT)
    assert _canon(sanitize_delivery_event(event)) == _canon(SANITIZED_EVENT)
    assert _canon(event) == _canon(EVENT)


@pytest.mark.parametrize(("name", "policy", "expected"), ENRICHMENT_CASES)
def test_enrichment_parity(name: str, policy: str, expected: tuple[Any, ...]) -> None:
    outcome = _outcome(execute_enrichment, EVENT, ENRICHMENTS[name], policy, emit_logs=False)
    if outcome[0] == "ok":
        result = outcome[1]
        outcome = (
            "ok",
            result.event,
            [dataclasses.asdict(w) for w in result.warnings],
            [dataclasses.asdict(e) for e in result.field_errors],
        )
    assert _canon(outcome) == _canon(expected)


@pytest.mark.parametrize(("name", "expected"), MAPPING_CASES)
def test_mapping_with_transforms_parity(name: str, expected: tuple[Any, ...]) -> None:
    outcome = _outcome(apply_mappings_with_results, [EVENT, {"msg": "user=z"}], MAPPINGS[name])
    if outcome[0] == "ok":
        outcome = (
            "ok",
            [
                (
                    r.mapped_event,
                    [dataclasses.asdict(e) for e in r.field_errors],
                    dataclasses.asdict(r.event_error) if r.event_error else None,
                )
                for r in outcome[1]
            ],
        )
    assert _canon(outcome) == _canon(expected)


def test_parity_fixture_floats_are_special() -> None:
    assert math.isnan(EVENT["nan"]) and math.copysign(1.0, EVENT["neg0"]) == -1.0
