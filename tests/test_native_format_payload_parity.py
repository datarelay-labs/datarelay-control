"""Differential parity: Rust data-plane formatters and payload bookkeeping vs legacy Python.

The oracle is ``tests/legacy_dataplane_reference.py`` (the Python implementations from
0cdea717). Every comparison covers both the value and the raised exception (type and
message), over fixtures plus generated events with unicode, emoji, lone surrogates, big
integers, floats and nesting.
"""

from __future__ import annotations

import copy
import math
import random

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
from tests import legacy_dataplane_reference as ref

SEED = 5425
CTX = {
    "stream_name": "Stream \u00e9 \U0001f600",
    "stream_id": 7,
    "destination_name": "dest\nname",
    "destination_type": "SYSLOG_TCP",
    "route_id": 2**70,
    "timestamp_iso": " 2026-01-02T03:04:05Z ",
}


def _outcome(fn, *args, **kwargs):
    try:
        return ("ok", fn(*args, **kwargs))
    except Exception as exc:  # noqa: BLE001 - parity covers the raised exception too
        return ("err", type(exc).__name__, str(exc))


def _same(a, b) -> bool:
    return repr(a) == repr(b)


def _rand_text(rng: random.Random) -> str:
    alphabet = [
        "a", "Z", "_", "0", " ", "\t", "\n", "\r", "\x00", "\x1f", "\x7f", "\x85", "\u2028",
        "\u2029", "\u00e9", "\u4e2d", "\U0001f600", "\ud800", "\udfff", "{", "}", ".", "'",
        "\\", '"', "$", "[", "]", "\u3000", "\xa0",
    ]
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 8)))


def _rand_scalar(rng: random.Random):
    kind = rng.randrange(9)
    if kind == 0:
        return None
    if kind == 1:
        return rng.choice([True, False])
    if kind == 2:
        return rng.choice([0, -1, 2**53 + 1, -(2**63), 2**64 + 1, 10**40, rng.randint(-1000, 1000)])
    if kind == 3:
        return rng.choice([0.0, -0.0, 1.5, 1e300, -2.5e-308, 0.1 + 0.2, 1e16, 123456789.125])
    if kind == 4:
        return rng.choice(["", "  ", " x ", "1", "  2**64  "])
    return _rand_text(rng)


def _rand_value(rng: random.Random, depth: int = 0):
    if depth >= 4 or rng.random() < 0.45:
        return _rand_scalar(rng)
    if rng.random() < 0.4:
        return [_rand_value(rng, depth + 1) for _ in range(rng.randint(0, 5))]
    return {_rand_key(rng): _rand_value(rng, depth + 1) for _ in range(rng.randint(0, 5))}


def _rand_key(rng: random.Random) -> str:
    return rng.choice(["event_id", "id", "stellar_uuid", "stellarUuid", "a", "b.c", "__gdc_x", "x y"]) + (
        _rand_text(rng) if rng.random() < 0.3 else ""
    )


def _rand_event(rng: random.Random) -> dict:
    event = {_rand_key(rng): _rand_value(rng) for _ in range(rng.randint(0, 6))}
    for key in ("event_id", "id", "stellar_uuid", "stellarUuid", "classification_level", "classification_level_gdc"):
        if rng.random() < 0.3:
            event[key] = _rand_scalar(rng)
    if rng.random() < 0.2:
        event["nested"] = {"key": _rand_scalar(rng), "deep": {"k": _rand_scalar(rng)}}
    return event


def _events(count: int, seed: int = SEED) -> list[dict]:
    rng = random.Random(seed)
    return [_rand_event(rng) for _ in range(count)]


# --- message prefix ---------------------------------------------------------------------

TEMPLATES = [
    "<134> gdc generic-connector event:",
    "{{timestamp}} {{stream.name}} {{stream.id}} {{destination.name}} {{destination.type}} {{route.id}}",
    "{{ event.id }}|{{event.event_id}}|{{event.missing}}|{{event.}}|{{event. id }}|{{unknown}}",
    "{{}} {{ }} {{{event.id}}} {{event.id}}}} {{{{event.id}} {{a}b}} {event.id} {{event.id}",
    "{{\u3000event.id\u3000}} {{\tevent.nested\n}} {{event.classification_level}}  \t ",
    "\U0001f600{{event.stellar_uuid}}\ud800{{stream.name}}\x00",
    "",
    "   ",
]


@pytest.mark.parametrize("template", TEMPLATES)
def test_resolve_message_prefix_template_parity(template: str) -> None:
    for event in _events(60):
        for ctx in (CTX, {"timestamp_iso": "fixed"}, {"stream_id": None, "route_id": 0, "timestamp_iso": "t"}):
            assert _same(
                _outcome(resolve_message_prefix_template, template, event=event, context=ctx),
                _outcome(ref.resolve_message_prefix_template, template, event=event, context=ctx),
            )


def test_generated_templates_parity() -> None:
    rng = random.Random(SEED)
    pieces = ["{", "}", "{{", "}}", " ", "event.", "id", "a", "stream.id", "timestamp", "\n", "\U0001f600"]
    events = _events(20)
    for _ in range(400):
        template = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 12)))
        event = rng.choice(events)
        assert _same(
            _outcome(resolve_message_prefix_template, template, event=event, context=CTX),
            _outcome(ref.resolve_message_prefix_template, template, event=event, context=CTX),
        ), template


@pytest.mark.parametrize("destination_type", ["SYSLOG_TCP", "syslog_udp", "WEBHOOK_POST", "", None])
@pytest.mark.parametrize(
    "route_formatter",
    [
        None,
        {},
        {"message_prefix_enabled": True, "message_prefix_template": TEMPLATES[1]},
        {"message_prefix_enabled": True, "message_prefix_template": TEMPLATES[2] + "\n\x85\u2028"},
        {"message_prefix_enabled": False},
    ],
)
def test_delivery_lines_parity(destination_type, route_formatter) -> None:
    events = _events(40)
    expected = [
        _outcome(ref.format_single_delivery_line, ev, route_formatter, destination_type, prefix_context=CTX)
        for ev in events
    ]
    for ev, want in zip(events, expected):
        assert _same(
            _outcome(format_single_delivery_line, ev, route_formatter, destination_type, prefix_context=CTX), want
        )
    if all(item[0] == "ok" for item in expected):
        lines = format_delivery_lines_syslog(events, route_formatter, destination_type, prefix_context=CTX)
        assert lines == [item[1] for item in expected]


def test_compact_event_json_parity() -> None:
    cases = _events(200) + [{"nan": math.nan, "inf": -math.inf}, {1: "int key", None: 1, 2.5: True}]
    for event in cases:
        assert _same(_outcome(compact_event_json, event), _outcome(ref.compact_event_json, event))
    assert _same(_outcome(compact_event_json, {"x": object()}), _outcome(ref.compact_event_json, {"x": object()}))


def test_webhook_prefixed_body_parity() -> None:
    events = _events(50)
    for template in TEMPLATES:
        for batch in (events, events[:1], []):
            assert _same(
                _outcome(webhook_prefixed_body, batch, template, CTX),
                _outcome(ref.webhook_prefixed_body, batch, template, CTX),
            )


# --- RFC 5424 ---------------------------------------------------------------------------

RFC_CONFIGS = [
    {},
    {"facility": "local7", "severity": "warning", "hostname": "h", "app_name": "a", "procid": "9", "tag": "m"},
    {"syslog": {"facility": 3, "severity": 0}},
    {"facility": 99},
    {"hostname": "bad host"},
    {"syslog": "not a dict"},
]


@pytest.mark.parametrize("config", RFC_CONFIGS)
@pytest.mark.parametrize("stamp", ["2026-03-04T05:06:07.123456+09:00", "2026-03-04T05:06:07Z", "-", "bad", "2026-01-01T00:00:00"])
def test_rfc5424_parity(config, stamp) -> None:
    events = _events(30) + [{"nan": math.nan}, {"big": "x" * (1024 * 1024)}]
    for event in events:
        assert _same(
            _outcome(rfc5424_json, event, config, timestamp_iso=stamp),
            _outcome(ref.rfc5424_json, event, config, timestamp_iso=stamp),
        )
    for batch in (events[:30], [], ["not a dict"], [{"a": 1}, "not a dict"]):
        want = []
        for event in batch:
            item = _outcome(ref.rfc5424_json, event, config, timestamp_iso=stamp)
            want.append(item)
            if item[0] == "err":
                break
        got = _outcome(rfc5424_messages, batch, config, timestamp_iso=stamp)
        if want and want[-1][0] == "err":
            assert _same(got, want[-1])
        else:
            assert _same(got, ("ok", [item[1] for item in want]))


def test_rfc5424_now_timestamp_shape() -> None:
    message = rfc5424_json({"a": 1}, {})
    reference = ref.rfc5424_json({"a": 1}, {})
    assert message.split(b" ", 2)[0] == reference.split(b" ", 2)[0]
    assert message.split(b" ", 2)[2] == reference.split(b" ", 2)[2]
    stamp = message.split(b" ", 2)[1].decode()
    assert stamp.endswith("Z") and stamp[:19] == ref._timestamp(stamp)[:19]


# --- checkpoint fingerprints --------------------------------------------------------------


def test_event_fingerprints_and_anchor_parity() -> None:
    events = _events(300)
    events += [events[0], dict(events[1]), {"__gdc_dedup_key": "k", "a": 1}, {"a": 1}, "scalar", 5, None]
    events += [{"nan": math.nan, "inf": math.inf}, {"obj": ValueError("v")}, {1: "a"}, {"x": {2: 1, "b": 2}}]
    assert _same(_outcome(event_fingerprints, events), _outcome(ref.event_fingerprints, events))
    assert _same(_outcome(event_fingerprints, [{"a": 1, 2: 3}]), _outcome(ref.event_fingerprints, [{"a": 1, 2: 3}]))
    for base in (None, {}, [], "", 0, {"cursor": 2**64, "t": "\u00e9\ud800"}, {"a": [1.5, None]}, events[3]):
        assert _same(_outcome(checkpoint_anchor, base), _outcome(ref.checkpoint_anchor, base))


# --- classification -----------------------------------------------------------------------


def test_classification_read_and_stamp_parity() -> None:
    events = _events(200) + [{"classification_level": None, "classification_level_gdc": 3}, {}]
    assert read_classification_levels(events) == [ref.read_classification_level(ev) for ev in events]
    for ev in events:
        assert read_classification_level(ev) == ref.read_classification_level(ev)

    ours = copy.deepcopy(events)
    theirs = copy.deepcopy(events)
    assert stamp_classification_levels(ours, "restricted") == len(theirs)
    for ev in theirs:
        ref.stamp_classification_level(ev, "restricted")
    assert repr(ours) == repr(theirs)

    single, legacy = {"classification_level": "x"}, {"classification_level": "x"}
    stamp_classification_level(single, "public")
    ref.stamp_classification_level(legacy, "public")
    assert list(single.items()) == list(legacy.items())


# --- stream dedup -------------------------------------------------------------------------

DEDUP_CONFIGS = [
    StreamDedupConfig(enabled=True, key_field="event_id"),
    StreamDedupConfig(enabled=True, key_field=" stellar_uuid ", duplicate_handling="keep_latest"),
    StreamDedupConfig(enabled=True, key_field="id", duplicate_handling="keep_latest"),
    StreamDedupConfig(enabled=True, key_field="nested.key"),
    StreamDedupConfig(enabled=True, key_field="$.nested.deep.k", duplicate_handling="keep_latest"),
    StreamDedupConfig(enabled=True, key_field="custom_jsonpath", custom_jsonpath="$.nested.key"),
    StreamDedupConfig(enabled=True, key_field="custom_jsonpath", custom_jsonpath=""),
    StreamDedupConfig(enabled=True, key_field="custom_jsonpath", custom_jsonpath="$[bad"),
    StreamDedupConfig(enabled=True, key_field="a"),
]


@pytest.mark.parametrize("config", DEDUP_CONFIGS)
def test_dedup_keys_and_queue_parity(config: StreamDedupConfig) -> None:
    events = _events(250, seed=SEED + 1)
    events += [events[0], copy.deepcopy(events[5]), {"event_id": 2**64, "id": 1.0, "stellarUuid": " u "}]
    assert extract_dedup_keys_for_batch(events, config) == [ref.extract_dedup_key(ev, config) for ev in events]

    seeds = {"1", "True"}
    originals = copy.deepcopy(events)
    queue = StreamDedupQueue(config=config, seed_keys=seeds)
    got = queue.ingest(events)
    assert repr(got) == repr(ref.dedup_ingest(originals, config, seeds))
    assert repr(events) == repr(originals)  # input events are never mutated
    for out in got:
        assert all(out is not ev for ev in events)


# --- transport metadata -------------------------------------------------------------------


def test_copy_transport_metadata_parity() -> None:
    rng = random.Random(SEED)
    keys = ["s3_key", "s3_etag", "gdc_db_watermark", "remote_path", "gdc_remote_host", "__gdc_dedup_key",
            "__gdc_dedup_queue_id", "other"]
    raw = [{k: _rand_scalar(rng) for k in keys if rng.random() < 0.5} for _ in range(100)] + ["x", {"s3_key": 1}]
    transformed = [{k: "t" for k in keys if rng.random() < 0.3} for _ in range(100)] + [{"a": 1}, "y"]
    ours, theirs = copy.deepcopy(transformed), copy.deepcopy(transformed)
    _copy_transport_metadata(raw, ours)
    ref.copy_transport_metadata(raw, theirs)
    assert repr(ours) == repr(theirs)
    shorter = copy.deepcopy(transformed[:-1])
    _copy_transport_metadata(raw, shorter)
    assert repr(shorter) == repr(transformed[:-1])


# --- schema observation -------------------------------------------------------------------


@pytest.mark.parametrize("max_depth,max_paths", [(8, 500), (2, 500), (8, 7), (0, 3), (3, 1)])
def test_schema_paths_parity(max_depth: int, max_paths: int) -> None:
    events = _events(120, seed=SEED + 2) + [
        {"list": [1, [2, [3]], {"k": None}, {"k": 1.5}, 4], "x": {1: "int key"}},
        {"we'ird\\key\n\x01": {"\u00e9": [{"a": True}, {"a": 1}]}},
        [1, 2],
        "scalar",
    ]
    for event in events:
        assert _same(
            _outcome(collect_paths_from_event, event, max_depth=max_depth, max_paths=max_paths),
            _outcome(ref.collect_paths_from_event, event, max_depth=max_depth, max_paths=max_paths),
        )
    for max_events in (0, 5, len(events), -3):
        assert _same(
            _outcome(collect_paths_from_events, events, max_depth=max_depth, max_paths=max_paths, max_events=max_events),
            _outcome(
                ref.collect_paths_from_events, events, max_depth=max_depth, max_paths=max_paths, max_events=max_events
            ),
        )

    permitted = ref.collect_paths_from_events(events, max_depth=max_depth, max_paths=10_000, max_events=len(events))
    batch = collect_occurrence_batch(events, batch_paths=permitted, max_depth=max_depth, max_paths=max_paths)
    counts, warnings = ref.occurrence_counts(events, set(permitted), max_depth=max_depth, max_paths=max_paths)
    if len(permitted) >= max_paths:
        warnings = sorted({*warnings, "union_path_limit"})
    assert batch.present_by_path == counts
    assert list(batch.warnings) == warnings
    assert batch.complete is (not warnings)


# --- NDJSON ---------------------------------------------------------------------------------

NDJSON_BODIES = [
    b'{"a":1}\n{"b":2}\n',
    b'\n  {"a":1}  \r\n\r\n{"big":18446744073709551617,"f":1e400}\n',
    b'{"a":1}\n[1]\n{bad\n',
    b'{"a":1}\n{bad\n[1]\n',
    '{"e":"\U0001f600"}\u2028{"x":"\\ud800"}\x1c{"y":1}'.encode(),
    b'{"a":NaN}\n{"a":-Infinity}',
    b"",
    b'{"a":1}\n' + b"[" * 20000 + b"]" * 20000,
]


@pytest.mark.parametrize("body", NDJSON_BODIES)
def test_parse_ndjson_parity(body: bytes) -> None:
    got = _outcome(_parse_ndjson, body)
    want = _outcome(ref.parse_ndjson, body)
    if want[0] == "err" and want[1] == "InvalidNdjson":
        assert got[0] == "err" and got[1] == WebhookInvalidPayload.__name__ and got[2] == want[2]
    else:
        assert _same(got, want)
