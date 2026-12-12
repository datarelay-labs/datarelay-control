"""Parity: Rust data-plane formatters and payload bookkeeping vs the retired Python data plane.

``native_format_payload_parity_golden.json.xz`` holds the inputs and the outcomes the
retired Python implementations (commit 0cdea717) produced for them, recorded once: the
seeded generated events (unicode, emoji, lone surrogates, big integers, special floats,
nesting), the fixed edge cases and, for every call, either the returned value or the
raised exception (type name and message). The same calls run here against the current
code (which goes through ``app.runtime.dataplane``) and must give identical results,
compared by ``repr`` (types, key order and float signs included).

Fixture value encoding (lossless; everything that JSON cannot carry exactly is tagged):
``null``/``true``/``false``, strings without surrogates and integers within +-2**53 are
plain JSON. Otherwise a value is a list whose first item is a tag:
``["i", "<decimal>"]`` int, ``["f", "<repr>"]`` float (also ``nan``, ``inf``, ``-0.0``),
``["su", "<unicode_escape>"]`` str containing surrogates, ``["y", "<base64>"]`` bytes,
``["l", [...]]`` list, ``["t", [...]]`` tuple, ``["d", [k1, v1, k2, v2, ...]]`` dict
(keys encoded too, order kept), ``["obj"]`` a fresh ``object()``,
``["exc", "<builtin name>", [args]]`` an exception instance.
"""

from __future__ import annotations

import base64
import copy
import itertools
import json
import lzma
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from app.checkpoints.route_delivery_state import checkpoint_anchor, event_fingerprints
from app.classification.field_keys import (
    read_classification_level,
    read_classification_levels,
    stamp_classification_level,
    stamp_classification_levels,
)
from app.formatters.message_prefix import (
    compact_event_json,
    format_delivery_lines_syslog,
    format_single_delivery_line,
    resolve_message_prefix_template,
)
from app.formatters.rfc5425_format import rfc5424_json, rfc5424_messages
from app.runners.route_stage import _copy_transport_metadata
from app.runners.stream_dedup import StreamDedupConfig, StreamDedupQueue, extract_dedup_keys_for_batch
from app.runners.webhook_receiver import WebhookInvalidPayload, _parse_ndjson
from app.runtime.dataplane import webhook_prefixed_body
from app.schema_observation.occurrence_tracking import collect_occurrence_batch
from app.schema_observation.path_walker import collect_paths_from_event, collect_paths_from_events

GOLDEN_PATH = Path(__file__).with_name("native_format_payload_parity_golden.json.xz")
_EXC_TYPES = {"ValueError": ValueError}


def decode(data: Any) -> Any:
    if data is None or type(data) in (bool, int, str):
        return data
    tag = data[0]
    if tag == "i":
        return int(data[1])
    if tag == "f":
        return float(data[1])
    if tag == "su":
        return data[1].encode("ascii").decode("unicode_escape")
    if tag == "y":
        return base64.b64decode(data[1])
    if tag == "l":
        return [decode(item) for item in data[1]]
    if tag == "t":
        return tuple(decode(item) for item in data[1])
    if tag == "d":
        flat = data[1]
        return {decode(flat[i]): decode(flat[i + 1]) for i in range(0, len(flat), 2)}
    if tag == "obj":
        return object()
    if tag == "exc":
        return _EXC_TYPES[data[1]](*[decode(arg) for arg in data[2]])
    raise ValueError(f"unknown fixture tag {tag!r}")


_GOLDEN: dict[str, Any] = json.loads(lzma.decompress(GOLDEN_PATH.read_bytes()).decode("utf-8"))


def _events(spec: dict[str, Any]) -> list[Any]:
    """Fresh decoded copy of ``pool[:count] + extra``."""

    pool = _GOLDEN["pools"][spec["pool"]]
    assert len(pool) >= spec["count"]
    return [decode(e) for e in pool[: spec["count"]]] + [decode(e) for e in spec["extra"]]


def _outcome(fn, *args, **kwargs):
    try:
        return ("ok", fn(*args, **kwargs))
    except Exception as exc:  # noqa: BLE001 - parity covers the raised exception too
        return ("err", type(exc).__name__, str(exc))


def _same(a, b) -> bool:
    return repr(a) == repr(b)


def _short(value: Any, limit: int = 300) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + f"...<{len(text)} chars>"


class _Mismatches:
    def __init__(self) -> None:
        self.checked = 0
        self.items: list[str] = []

    def check(self, label: str, got: Any, want: Any) -> None:
        self.checked += 1
        if not _same(got, want):
            self.items.append(f"{label}: got {_short(got)} want {_short(want)}")

    def assert_none(self, expected_checks: int) -> None:
        assert self.checked == expected_checks
        assert not self.items, f"{len(self.items)}/{self.checked} differ from the recorded oracle:\n" + "\n".join(
            self.items[:10]
        )


TEMPLATES = [decode(t) for t in _GOLDEN["templates"]]
CTX = decode(_GOLDEN["context"])


# --- message prefix ---------------------------------------------------------------------


@pytest.mark.parametrize("index", range(len(TEMPLATES)), ids=[f"template{i}" for i in range(len(TEMPLATES))])
def test_resolve_message_prefix_template_parity(index: int) -> None:
    data = _GOLDEN["resolve_template"]
    template = TEMPLATES[index]
    events = _events(data["events"])
    contexts = [decode(c) for c in data["contexts"]]
    expected = data["expected"][index]
    assert len(expected) == len(events) == 60
    m = _Mismatches()
    for ev_i, (event, per_ctx) in enumerate(zip(events, expected)):
        assert len(per_ctx) == len(contexts)
        for ctx_i, (ctx, want) in enumerate(zip(contexts, per_ctx)):
            got = _outcome(resolve_message_prefix_template, template, event=event, context=ctx)
            m.check(f"event {ev_i} ctx {ctx_i}", got, decode(want))
    m.assert_none(len(events) * len(contexts))


def test_generated_templates_parity() -> None:
    data = _GOLDEN["generated_templates"]
    events = _events(data["events"])
    m = _Mismatches()
    for template_enc, event_index, want in data["cases"]:
        template = decode(template_enc)
        got = _outcome(resolve_message_prefix_template, template, event=events[event_index], context=CTX)
        m.check(repr(template), got, decode(want))
    m.assert_none(400)


_DL = _GOLDEN["delivery_lines"]
_DL_PARAMS = list(itertools.product(range(len(_DL["destination_types"])), range(len(_DL["route_formatters"]))))


@pytest.mark.parametrize("dt_index,rf_index", _DL_PARAMS, ids=[f"dest{d}-rf{r}" for d, r in _DL_PARAMS])
def test_delivery_lines_parity(dt_index: int, rf_index: int) -> None:
    destination_type = decode(_DL["destination_types"][dt_index])
    route_formatter = decode(_DL["route_formatters"][rf_index])
    events = _events(_DL["events"])
    expected = [decode(w) for w in _DL["expected"][dt_index][rf_index]]
    assert len(expected) == len(events) == 40
    m = _Mismatches()
    for ev_i, (ev, want) in enumerate(zip(events, expected)):
        got = _outcome(format_single_delivery_line, ev, route_formatter, destination_type, prefix_context=CTX)
        m.check(f"event {ev_i}", got, want)
    m.assert_none(len(events))
    if all(item[0] == "ok" for item in expected):
        lines = format_delivery_lines_syslog(events, route_formatter, destination_type, prefix_context=CTX)
        assert lines == [item[1] for item in expected]


def test_compact_event_json_parity() -> None:
    data = _GOLDEN["compact_event_json"]
    cases = _events(data["events"])  # 200 generated + nan/inf, non-str keys, unserialisable object()
    assert len(cases) == len(data["expected"]) == 203
    m = _Mismatches()
    for i, (event, want) in enumerate(zip(cases, data["expected"])):
        m.check(f"case {i}", _outcome(compact_event_json, event), decode(want))
    m.assert_none(203)


def test_webhook_prefixed_body_parity() -> None:
    data = _GOLDEN["webhook_prefixed_body"]
    events = _events(data["events"])
    m = _Mismatches()
    for t_i, (template, per_batch) in enumerate(zip(TEMPLATES, data["expected"])):
        for b_i, (batch, want) in enumerate(zip((events, events[:1], []), per_batch)):
            m.check(f"template {t_i} batch {b_i}", _outcome(webhook_prefixed_body, batch, template, CTX), decode(want))
    m.assert_none(len(TEMPLATES) * 3)


# --- RFC 5424 ---------------------------------------------------------------------------

_RFC = _GOLDEN["rfc5424"]
_RFC_PARAMS = list(itertools.product(range(len(_RFC["configs"])), range(len(_RFC["stamps"]))))


@pytest.mark.parametrize("config_index,stamp_index", _RFC_PARAMS, ids=[f"config{c}-stamp{s}" for c, s in _RFC_PARAMS])
def test_rfc5424_parity(config_index: int, stamp_index: int) -> None:
    config = decode(_RFC["configs"][config_index])
    stamp = decode(_RFC["stamps"][stamp_index])
    expected = _RFC["expected"][config_index][stamp_index]
    events = _events(_RFC["events"])  # 30 generated + {"nan": nan} + a 1 MiB string event
    assert len(events) == len(expected["events"]) == 32
    m = _Mismatches()
    for ev_i, (event, want) in enumerate(zip(events, expected["events"])):
        m.check(f"event {ev_i}", _outcome(rfc5424_json, event, config, timestamp_iso=stamp), decode(want))
    batches = [events[:30]] + [decode(b) for b in _RFC["batches"]]
    for b_i, (batch, want) in enumerate(zip(batches, expected["batches"])):
        m.check(f"batch {b_i}", _outcome(rfc5424_messages, batch, config, timestamp_iso=stamp), decode(want))
    m.assert_none(len(events) + 4)


def test_rfc5424_now_timestamp_shape() -> None:
    data = _GOLDEN["rfc5424_now"]
    message = rfc5424_json(decode(data["event"]), decode(data["config"]))
    head, stamp, tail = message.split(b" ", 2)
    assert head == decode(data["head"])
    assert tail == decode(data["tail"])
    text = stamp.decode()
    # The reference emitted ``datetime.isoformat()`` of the current UTC time with ``Z``.
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{6})?Z", text), text
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    assert abs((datetime.now(timezone.utc) - parsed).total_seconds()) < 300


# --- checkpoint fingerprints --------------------------------------------------------------


def test_event_fingerprints_and_anchor_parity() -> None:
    data = _GOLDEN["fingerprints"]
    events = _events(data["events"])
    assert len(events) == 311
    m = _Mismatches()
    m.check("events", _outcome(event_fingerprints, events), decode(data["expected"]))
    int_key_input, int_key_want = data["int_key_case"]
    m.check("int key", _outcome(event_fingerprints, decode(int_key_input)), decode(int_key_want))
    for i, (base, want) in enumerate(data["anchors"]):
        m.check(f"anchor {i}", _outcome(checkpoint_anchor, decode(base)), decode(want))
    m.assert_none(2 + 8)


# --- classification -----------------------------------------------------------------------


def test_classification_read_and_stamp_parity() -> None:
    data = _GOLDEN["classification"]
    events = _events(data["events"])
    levels = decode(data["levels"])
    assert len(events) == len(levels) == 202
    assert read_classification_levels(events) == levels
    for ev, want in zip(events, levels):
        assert read_classification_level(ev) == want

    ours = copy.deepcopy(events)
    assert stamp_classification_levels(ours, data["stamp_level"]) == len(events)
    assert repr(ours) == repr(decode(data["stamped"]))

    single = decode(data["single"]["input"])
    stamp_classification_level(single, data["single"]["level"])
    assert list(single.items()) == list(decode(data["single"]["expected"]).items())


# --- stream dedup -------------------------------------------------------------------------

_DEDUP = _GOLDEN["dedup"]


@pytest.mark.parametrize(
    "index", range(len(_DEDUP["configs"])), ids=[f"config{i}" for i in range(len(_DEDUP["configs"]))]
)
def test_dedup_keys_and_queue_parity(index: int) -> None:
    config = StreamDedupConfig(**decode(_DEDUP["configs"][index]))
    expected = _DEDUP["expected"][index]
    events = _events(_DEDUP["events"])
    keys = decode(expected["keys"])
    assert len(events) == len(keys) == 253
    assert extract_dedup_keys_for_batch(events, config) == keys

    seeds = set(decode(_DEDUP["seeds"]))
    originals = copy.deepcopy(events)
    queue = StreamDedupQueue(config=config, seed_keys=seeds)
    got = queue.ingest(events)
    assert repr(got) == repr(decode(expected["ingest"]))
    assert repr(events) == repr(originals)  # input events are never mutated
    for out in got:
        assert all(out is not ev for ev in events)


# --- transport metadata -------------------------------------------------------------------


def test_copy_transport_metadata_parity() -> None:
    data = _GOLDEN["transport_metadata"]
    raw = decode(data["raw"])
    transformed = decode(data["transformed"])
    assert len(raw) == len(transformed) == 102
    ours = copy.deepcopy(transformed)
    _copy_transport_metadata(raw, ours)
    assert repr(ours) == repr(decode(data["expected"]))
    shorter = copy.deepcopy(transformed[:-1])
    _copy_transport_metadata(raw, shorter)
    assert repr(shorter) == repr(decode(data["shorter_expected"]))
    assert repr(shorter) == repr(transformed[:-1])


# --- schema observation -------------------------------------------------------------------

_SCHEMA = _GOLDEN["schema_paths"]


@pytest.mark.parametrize(
    "index",
    range(len(_SCHEMA["expected"])),
    ids=[f"depth{c['max_depth']}-paths{c['max_paths']}" for c in _SCHEMA["expected"]],
)
def test_schema_paths_parity(index: int) -> None:
    case = _SCHEMA["expected"][index]
    max_depth, max_paths = case["max_depth"], case["max_paths"]
    events = _events(_SCHEMA["events"])
    assert len(events) == len(case["per_event"]) == 124
    m = _Mismatches()
    for ev_i, (event, want) in enumerate(zip(events, case["per_event"])):
        got = _outcome(collect_paths_from_event, event, max_depth=max_depth, max_paths=max_paths)
        m.check(f"event {ev_i}", got, decode(want))
    for max_events, want in case["per_max_events"]:
        got = _outcome(
            collect_paths_from_events, events, max_depth=max_depth, max_paths=max_paths, max_events=max_events
        )
        m.check(f"max_events {max_events}", got, decode(want))
    m.assert_none(len(events) + 4)

    permitted = decode(case["permitted"])
    batch = collect_occurrence_batch(events, batch_paths=permitted, max_depth=max_depth, max_paths=max_paths)
    counts, warnings = decode(case["counts"]), decode(case["warnings"])
    if len(permitted) >= max_paths:
        warnings = sorted({*warnings, "union_path_limit"})
    assert batch.present_by_path == counts
    assert list(batch.warnings) == warnings
    assert batch.complete is (not warnings)


# --- NDJSON ---------------------------------------------------------------------------------

_NDJSON = _GOLDEN["ndjson"]


@pytest.mark.parametrize("index", range(len(_NDJSON)), ids=[f"body{i}" for i in range(len(_NDJSON))])
def test_parse_ndjson_parity(index: int) -> None:
    body_enc, want_enc = _NDJSON[index]
    body = decode(body_enc)
    got = _outcome(_parse_ndjson, body)
    want = decode(want_enc)
    if want[0] == "err" and want[1] == "InvalidNdjson":
        assert got[0] == "err" and got[1] == WebhookInvalidPayload.__name__ and got[2] == want[2]
    else:
        assert _same(got, want)
