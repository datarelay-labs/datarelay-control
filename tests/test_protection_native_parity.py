"""Parity of the Rust protection and sensitive-detection data plane with the Python reference.

``protection_native_parity_golden.json.gz`` holds inputs and the results the retired
Python implementation (commit 0cdea717) produced for them: fixture-style events with
Unicode, lone surrogates, integers beyond 2**53, special floats, ``str``/``int``
subclasses, legacy, quoted, indexed and wildcard field paths, malformed paths and
every Protection mode, plus field-name/pattern rules, free-text findings and AI
policy payload conditions. The same computations run here against the current
implementation and must produce identical results (values, types, key order,
counts, warnings and error messages).

Two results were recorded again on purpose for BFS run 28, because the reference let values
leave in clear: a trailing wildcard (``$.tags[]``, ``$.tags[][]``) now selects the list items
(37 cases), and detection looks at every list item, at quoted field names and at every text of
a field instead of the first one, so it only reports more fields, never fewer.
"""

from __future__ import annotations

import copy
import enum
import gzip
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest

GOLDEN_PATH = Path(__file__).with_name("protection_native_parity_golden.json.gz")
HMAC_SALT = b"gdc-protection-parity-salt"
DEFAULT_LIMITS = (64, 5000, 500)
SMALL_LIMITS = (3, 7, 2)
AI_FINDING_CLASS_SETS = [set(), {"pii"}, {"secret"}, {"security_metadata"}, {"pii", "secret"}, {"other"}]


class StrSub(str):
    pass


class IntSub(int):
    pass


class Color(enum.IntEnum):
    RED = 3


# --- tagged JSON encoding of inputs -------------------------------------------------


def encode(value: Any) -> Any:
    t = type(value)
    if value is None:
        return ["n"]
    if t is bool:
        return ["b", value]
    if t is int:
        return ["i", str(value)]
    if t is float:
        return ["f", repr(value)]
    if t is str:
        return ["s", value]
    if t is StrSub:
        return ["ss", str.__str__(value)]
    if t is IntSub:
        return ["is", str(int(value))]
    if t is Color:
        return ["enum", value.name]
    if t is dict:
        return ["d", [[k, encode(v)] for k, v in value.items()]]
    if t is list:
        return ["l", [encode(v) for v in value]]
    raise TypeError(f"cannot encode {t!r}")


def decode(data: Any) -> Any:
    tag = data[0]
    if tag == "n":
        return None
    if tag == "b":
        return bool(data[1])
    if tag == "i":
        return int(data[1])
    if tag == "f":
        return float(data[1])
    if tag == "s":
        return data[1]
    if tag == "ss":
        return StrSub(data[1])
    if tag == "is":
        return IntSub(int(data[1]))
    if tag == "enum":
        return Color[data[1]]
    if tag == "d":
        return {k: decode(v) for k, v in data[1]}
    if tag == "l":
        return [decode(v) for v in data[1]]
    raise ValueError(f"unknown tag {tag!r}")


def canon(value: Any) -> Any:
    """Type-exact, order-preserving, compact JSON description of a result."""

    t = type(value)
    if t is str or t is bool or value is None:
        return value
    if t is dict:
        return {"d": [[canon(k), canon(v)] for k, v in value.items()]}
    if t is list:
        return {"l": [canon(v) for v in value]}
    if t is tuple:
        return {"t": [canon(v) for v in value]}
    if t is int:
        return {"i": str(value)}
    if t is float:
        return {"f": repr(value)}
    if hasattr(value, "__dataclass_fields__"):
        return {"dc": [t.__name__, canon(dict(vars(value)))]}
    return {"o": [t.__name__, repr(value)]}


def guard(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return ["ok", canon(fn(*args, **kwargs))]
    except Exception as exc:  # noqa: BLE001 - errors are part of the contract
        return ["exc", type(exc).__name__, str(exc)]


# --- computations shared with the golden recorder ----------------------------------


def hmac_key_for_stream(stream_id: int) -> bytes:
    return f"{stream_id}:".encode("utf-8") + HMAC_SALT


def rule_obj(spec: dict[str, Any], stream_id: int = 7) -> SimpleNamespace:
    return SimpleNamespace(
        id=spec["id"],
        stream_id=stream_id,
        field_path=spec["field_path"],
        protection_mode=spec["protection_mode"],
        enabled=True,
    )


def token_map_for(targets: list[dict[str, str]]) -> dict[tuple[str, str], str]:
    """Deterministic vault stand-in; a quarter of the targets stay unresolved."""

    token_map = {}
    for target in targets:
        original = target["original_value"]
        digest = hashlib.sha256(original.encode("utf-8", "surrogatepass")).hexdigest()
        if int(digest[0], 16) % 4 != 0:
            token_map[(target["field_path"], original)] = "tok_" + digest[:12]
    return token_map


def compute_engine_case(api: SimpleNamespace, events: list[Any], rule_specs: list[dict[str, Any]]) -> dict[str, Any]:
    rules = [rule_obj(spec) for spec in rule_specs]
    out: dict[str, Any] = {}
    out["targets"] = guard(api.collect_tokenization_targets, copy.deepcopy(events), rules)
    try:
        targets = api.collect_tokenization_targets(copy.deepcopy(events), rules)
    except Exception:  # noqa: BLE001
        targets = []
    token_map = token_map_for(targets)
    sequence = []
    for event in copy.deepcopy(events):
        steps = []
        for rule in rules:
            if not isinstance(event, dict):
                break
            steps.append(guard(api.apply_rule_to_event, event, rule, token_map=token_map))
            steps.append(canon(event))
        sequence.append(steps)
    out["apply_sequence"] = sequence
    non_token_rules = [rule for rule in rules if rule.protection_mode != "tokenization"]
    batch_input = copy.deepcopy(events)
    before = canon(batch_input)

    def run_batch() -> dict[str, Any]:
        result = api.protect_batch(batch_input, non_token_rules, stream_id=7)
        return {
            "events": result.events,
            "masked": result.masked_field_applications,
            "warning_count": result.warning_count,
            "warnings": [(w.field_path, w.rule_id, w.error_message) for w in result.warnings],
        }

    out["batch"] = guard(run_batch)
    out["batch_input_unchanged"] = canon(batch_input) == before
    dict_events = [event for event in events if isinstance(event, dict)]
    for name, limits in (("default", DEFAULT_LIMITS), ("small", SMALL_LIMITS)):
        api.set_limits(limits)
        out[f"detect_{name}"] = guard(api.detect_hits_for_batch, copy.deepcopy(dict_events))
        out[f"paths_scanned_{name}"] = guard(api.count_scanned_paths, dict_events)
    api.set_limits(DEFAULT_LIMITS)
    return out


def ai_match_bits(api: SimpleNamespace, rules: list[Any], text: str, classes: set[str]) -> str:
    """Per-rule match flags as a compact ``"0"``/``"1"`` string (``"?"`` for a non-bool)."""

    flags = api.ai_rules_matching(rules, text=text, finding_classes=classes)
    return "".join("1" if flag is True else "0" if flag is False else "?" for flag in flags)


def compute_scalars(api: SimpleNamespace, data: dict[str, Any]) -> dict[str, Any]:
    paths = data["paths"]
    leaves = data["leaves"]
    texts = data["texts"]
    out: dict[str, Any] = {}
    out["parse"] = [guard(api.parse_field_path_segments, p) for p in paths]
    out["field_rules"] = [guard(api.evaluate_field_name_rules, p) for p in paths]
    out["leaf"] = [guard(api.leaf_segment, p) for p in paths]
    out["modes"] = [
        [
            guard(api.full_mask_value, v),
            guard(api.partial_mask_value, v),
            guard(api.hash_mask_value, v, stream_id=3, hmac_key=b"3:k"),
        ]
        for v in leaves
    ]
    samples = [v for v in leaves if isinstance(v, str)] + texts
    out["patterns"] = [
        guard(api.evaluate_pattern_rules, p, inferred_type=typ, sample_value=v)
        for p in data["pattern_paths"]
        for v in samples + [None]
        for typ in ("string", "integer")
    ]
    out["pem_email"] = [[guard(api.pem_pattern_match, v), guard(api.email_pattern_match, v)] for v in samples]
    out["findings"] = [guard(api.findings_from_text, t) for t in samples]
    ai_rules = [SimpleNamespace(inspection_type=i, condition_json=c) for i, c in data["ai_rules"]]
    out["ai"] = [
        guard(ai_match_bits, api, ai_rules, t, classes) for t in samples for classes in AI_FINDING_CLASS_SETS
    ]
    return out


# --- current implementation ---------------------------------------------------------


def current_api(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from app.config import settings
    from app.protection import engine, modes, policy_engine
    from app.sensitive_detection import detection, path_rules, pattern_rules

    monkeypatch.setattr(engine, "_hmac_key_for_stream", hmac_key_for_stream)

    def set_limits(limits: tuple[int, int, int]) -> None:
        depth, paths, events = limits
        monkeypatch.setattr(settings, "GDC_SENSITIVE_DETECTION_MAX_DEPTH", depth)
        monkeypatch.setattr(settings, "GDC_SENSITIVE_DETECTION_MAX_PATHS", paths)
        monkeypatch.setattr(settings, "GDC_SENSITIVE_DETECTION_MAX_EVENTS_PER_RUN", events)

    set_limits(DEFAULT_LIMITS)
    return SimpleNamespace(
        set_limits=set_limits,
        collect_tokenization_targets=engine.collect_tokenization_targets,
        apply_rule_to_event=engine.apply_rule_to_event,
        protect_batch=engine.protect_batch,
        parse_field_path_segments=engine.parse_field_path_segments,
        detect_hits_for_batch=detection.detect_hits_for_batch,
        count_scanned_paths=detection.count_scanned_paths,
        findings_from_text=policy_engine._findings_from_text,
        evaluate_field_name_rules=path_rules.evaluate_field_name_rules,
        leaf_segment=path_rules.leaf_segment,
        evaluate_pattern_rules=pattern_rules.evaluate_pattern_rules,
        pem_pattern_match=pattern_rules.pem_pattern_match,
        email_pattern_match=pattern_rules.email_pattern_match,
        full_mask_value=modes.full_mask_value,
        partial_mask_value=modes.partial_mask_value,
        hash_mask_value=modes.hash_mask_value,
        ai_rules_matching=policy_engine._ai_rules_matching,
    )


def _load_golden() -> dict[str, Any]:
    return json.loads(gzip.decompress(GOLDEN_PATH.read_bytes()).decode("utf-8"))


_GOLDEN = _load_golden()


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value))


@pytest.mark.parametrize("index", range(len(_GOLDEN["engine_cases"])))
def test_engine_case_matches_python_reference(index: int, monkeypatch: pytest.MonkeyPatch) -> None:
    case = _GOLDEN["engine_cases"][index]
    events = [decode(e) for e in case["events"]]
    got = _jsonable(compute_engine_case(current_api(monkeypatch), events, case["rules"]))
    expected = case["expected"]
    for key in expected:
        assert got[key] == expected[key], f"{key} differs for rules {case['rules']!r}"


def test_scalar_rules_match_python_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    data = _GOLDEN["scalars"]
    inputs = {
        "paths": data["paths"],
        "pattern_paths": data["pattern_paths"],
        "leaves": [decode(v) for v in data["leaves"]],
        "texts": data["texts"],
        "ai_rules": data["ai_rules"],
    }
    got = _jsonable(compute_scalars(current_api(monkeypatch), inputs))
    expected = data["expected"]
    assert sorted(got) == sorted(expected)
    for section, rows in expected.items():
        assert len(got[section]) == len(rows), section
        mismatches = [i for i, (a, b) in enumerate(zip(got[section], rows)) if a != b]
        assert not mismatches, f"{section}: first mismatches at {mismatches[:5]}"


def test_prefetched_targets_skip_shadowed_ephemeral_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """Targets collected by the route stage (rules + ephemeral rules) only mint tokens for
    tokenization rules that survive ephemeral de-duplication, like a fresh scan would."""

    from app.protection import engine, identity_vault

    calls: list[list[dict[str, str]]] = []

    def fake_tokens_batch(db: Any, *, stream_id: int, items: list[dict[str, str]]) -> Any:
        calls.append(list(items))
        token_map = {(item["field_path"], item["original_value"]): "TOK_" + item["original_value"] for item in items}
        return token_map, SimpleNamespace(batch_items=len(items), cache_hits=0, created=len(items))

    monkeypatch.setattr(identity_vault, "get_or_create_tokens_batch", fake_tokens_batch)
    monkeypatch.setattr(engine, "protection_enabled", lambda: True)
    persisted = [
        rule_obj({"id": 1, "field_path": "$.a", "protection_mode": "full_mask"}),
        rule_obj({"id": 2, "field_path": "$.b", "protection_mode": "tokenization"}),
    ]
    ephemeral = [rule_obj({"id": 3, "field_path": "$.a", "protection_mode": "tokenization"})]
    events = [{"a": "alpha", "b": "beta"}]
    targets = engine.collect_tokenization_targets(events, [*persisted, *ephemeral])
    assert {t["field_path"] for t in targets} == {"$.a", "$.b"}

    prefetched = engine.protect_batch(
        events, persisted, stream_id=7, db=object(), ephemeral_rules=ephemeral, tokenization_targets=targets
    )
    fresh = engine.protect_batch(events, persisted, stream_id=7, db=object(), ephemeral_rules=ephemeral)

    assert calls == [[{"field_path": "$.b", "original_value": "beta"}]] * 2
    assert prefetched.events == fresh.events == [{"a": "********", "b": "TOK_beta"}]
    assert prefetched.tokenization_batch_items == fresh.tokenization_batch_items == 1
