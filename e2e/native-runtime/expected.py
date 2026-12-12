"""Independent expected-output computation for the Native Runtime E2E.

Nothing here imports product code: every Route's output is derived by hand from
the documented Stream -> Route semantics (basic JSONPath mapping with unmapped
pass-through, per-field transforms, full-event JSONata mapping, enrichment
rules, protection modes, classification stamping, message prefix and RFC 5424
framing) using only the stdlib. The few JSONata / regex expressions used by the
scenario are evaluated here with plain Python equivalents.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
from typing import Any

import dataset
import scenario

_MISSING = object()

# ---------------------------------------------------------------- JSONPath (definite paths only)

_TOKEN_RE = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]|\[\*\]")


def path_tokens(path: str) -> list[Any]:
    assert path.startswith("$"), path
    rest = path[1:]
    out: list[Any] = []
    pos = 0
    while pos < len(rest):
        m = _TOKEN_RE.match(rest, pos)
        assert m, f"unsupported path {path}"
        if m.group(1) is not None:
            out.append(m.group(1))
        elif m.group(2) is not None:
            out.append(int(m.group(2)))
        else:
            out.append("*")
        pos = m.end()
    return out


def get_path(doc: Any, path: str) -> Any:
    node = doc
    for tok in path_tokens(path):
        if isinstance(tok, int):
            if not isinstance(node, list) or tok >= len(node):
                return _MISSING
            node = node[tok]
        else:
            if not isinstance(node, dict) or tok not in node:
                return _MISSING
            node = node[tok]
    return node


def extract_events(page: dict[str, Any]) -> list[dict[str, Any]]:
    items = get_path(page, scenario.STREAM_MAPPING["event_array_path"])
    return [copy.deepcopy(i) for i in items]


# ---------------------------------------------------------------- mapping


def _residual(event: dict[str, Any], paths: list[str]) -> dict[str, Any]:
    """Unmapped pass-through: drop consumed paths, prune containers they emptied."""

    residual = copy.deepcopy(event)
    selected = [tuple(path_tokens(p)) for p in paths if get_path(event, p) is not _MISSING]
    affected_ids: set[int] = set()
    for tokens in selected:
        node: Any = residual
        for tok in tokens[:-1]:
            node = node[tok]
            affected_ids.add(id(node))
    # deepest first; within one parent array delete high indexes first
    for tokens in sorted(set(selected), key=lambda t: (len(t), [(1, x) if isinstance(x, int) else (0, x) for x in t]), reverse=True):
        node = residual
        ok = True
        for tok in tokens[:-1]:
            if isinstance(tok, int):
                if not isinstance(node, list) or tok >= len(node):
                    ok = False
                    break
            elif not isinstance(node, dict) or tok not in node:
                ok = False
                break
            node = node[tok]
        if not ok:
            continue
        last = tokens[-1]
        if isinstance(last, int):
            if isinstance(node, list) and last < len(node):
                node.pop(last)
        elif isinstance(node, dict):
            node.pop(last, None)

    def prune(node: Any) -> None:
        if isinstance(node, dict):
            for key, child in list(node.items()):
                prune(child)
                if id(child) in affected_ids and isinstance(child, (dict, list)) and not child:
                    del node[key]
        elif isinstance(node, list):
            for idx in range(len(node) - 1, -1, -1):
                child = node[idx]
                prune(child)
                if id(child) in affected_ids and isinstance(child, (dict, list)) and not child:
                    node.pop(idx)

    prune(residual)
    return residual


def _deep_merge(output: dict[str, Any], residual: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(output)

    def merge(target: Any, source: Any) -> None:
        for key, val in source.items():
            if key not in target:
                target[key] = copy.deepcopy(val)
            elif isinstance(target[key], dict) and isinstance(val, dict):
                merge(target[key], val)
            elif isinstance(target[key], list) and isinstance(val, list):
                merge_list(target[key], val)

    def merge_list(target: list, source: list) -> None:
        for idx, val in enumerate(source):
            if idx >= len(target):
                target.append(copy.deepcopy(val))
            elif isinstance(target[idx], dict) and isinstance(val, dict):
                merge(target[idx], val)
            elif isinstance(target[idx], list) and isinstance(val, list):
                merge_list(target[idx], val)

    merge(merged, residual)
    return merged


def basic_mapping(event: dict[str, Any], field_mappings: dict[str, Any]) -> dict[str, Any]:
    basic = {k: v for k, v in field_mappings.items() if isinstance(v, str) and not k.startswith("_")}
    out: dict[str, Any] = {}
    for key, path in basic.items():
        val = get_path(event, path)
        out[key] = None if val is _MISSING else copy.deepcopy(val)
    return _deep_merge(out, _residual(event, list(basic.values())))


def _regex_extract(text: Any, pattern: str, group: int) -> Any:
    if text is None:
        return _MISSING
    m = re.search(pattern, text if isinstance(text, str) else str(text))
    return m.group(group) if m else _MISSING


def route_b_mapping(event: dict[str, Any]) -> dict[str, Any]:
    out = basic_mapping(event, scenario.ROUTE_B_MAPPING["field_mappings"])
    ctx = copy.deepcopy(event)
    ctx.update(copy.deepcopy(out))
    msg = ctx["message"]
    out["error_code"] = _regex_extract(msg, r"code=(E\d{3})", 1)
    out["src_ip"] = _regex_extract(msg, r"from (\d+\.\d+\.\d+\.\d+)", 1)
    out["user_upper"] = ctx["user"]["name"].upper()  # $uppercase(user.name)
    out["k_sum"] = sum(i["k"] for i in ctx["nested"]["items"])  # $sum(nested.items.k)
    assert out["error_code"] is not _MISSING and out["src_ip"] is not _MISSING
    return out


def _jsonata_number(value: float | int) -> float | int:
    """JSONata numbers are IEEE doubles; an integral arithmetic result is emitted as an integer."""

    if isinstance(value, float) and value.is_integer() and abs(value) < 2**53:
        return int(value)
    return value


def route_c_mapping(event: dict[str, Any]) -> dict[str, Any]:
    # {"id": event_id, "who": user.name, "n_tags": $count(tags), "amount_x2": payment.amount * 2,
    #  "big": counters.big, "head": $substring(message, 0, 10), "esc": text_escapes,
    #  "ks": nested.items.k, "sev": severity}
    return {
        "id": event["event_id"],
        "who": event["user"]["name"],
        "n_tags": len(event["tags"]),
        "amount_x2": _jsonata_number(event["payment"]["amount"] * 2),
        "big": event["counters"]["big"],
        "head": event["message"][:10],
        "esc": event["text_escapes"],
        "ks": [i["k"] for i in event["nested"]["items"]],
        "sev": event["severity"],
    }


# ---------------------------------------------------------------- enrichment


def _strip_internal(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_internal(v) for k, v in value.items() if not k.startswith("__")}
    if isinstance(value, list):
        return [_strip_internal(v) for v in value]
    return value


def stream_enrichment(event: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(event)
    for key, val in scenario.STREAM_ENRICHMENT["enrichment"].items():
        if key not in out or out[key] is None:
            out[key] = val
    return _strip_internal(out)


_SEVERITY_LABELS = {"1": "low", "2": "medium", "3": "high", "4": "critical"}


def route_b_enrichment(event: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(event)
    for key in ("vendor", "pipeline"):
        if key not in out or out[key] is None:
            out[key] = scenario.ROUTE_B_ENRICHMENT["enrichment"][key]
    out["label"] = f"{out['event_id']}:{out['error_code']}"
    sev = out.get("severity")
    if isinstance(sev, int) and sev >= 3:
        risk = "high"
    elif "corp" in str(out.get("email") or ""):
        risk = "corp"
    else:
        risk = "low"
    out["risk"] = risk
    if sev is not None:
        out["severity_label"] = _SEVERITY_LABELS[str(sev)]
    email = out.get("email")
    # $substringAfter(null, ...) is a JSONata signature error: the rule is skipped with a
    # FIELD_TRANSFORM_WARNING and the field is not set (not null).
    if isinstance(email, str):
        out["email_domain"] = email.split("@", 1)[1]
    out["phone_last4"] = re.search(r"(\d{4})$", out["phone"]).group(1)
    return _strip_internal(out)


# ---------------------------------------------------------------- protection / classification


def _full_mask(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        return "********"
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return None
    if isinstance(value, dict):
        return {}
    if isinstance(value, list):
        return []
    return "********"


def _partial_mask(value: Any) -> Any:
    if not isinstance(value, str):
        return _full_mask(value)
    text = value.strip()
    if "@" in text:
        local, _, domain = text.partition("@")
        parts = domain.split(".")
        return f"{local[0]}***@{parts[0][0]}***.{parts[-1]}"
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 7:
        return f"***{digits[-4:]}"
    return f"*******{text[-4:]}"


def _hash(value: Any, stream_id: int, salt: str) -> Any:
    if not isinstance(value, str):
        return _full_mask(value)
    key = f"{stream_id}:".encode() + salt.encode()
    return "sha256:" + hmac.new(key, value.encode("utf-8"), hashlib.sha256).hexdigest()


def protect(event: dict[str, Any], rules: list[dict[str, Any]], stream_id: int, salt: str) -> dict[str, Any]:
    out = copy.deepcopy(event)
    for rule in rules:
        field = rule["field_path"][2:]
        if field not in out:
            continue
        mode = rule["protection_mode"]
        if mode == "drop_field":
            del out[field]
        elif mode == "full_mask":
            out[field] = _full_mask(out[field])
        elif mode == "partial_mask":
            out[field] = _partial_mask(out[field])
        elif mode == "hash":
            out[field] = _hash(out[field], stream_id, salt)
    return out


# ---------------------------------------------------------------- wire formats


def webhook_json(body: Any) -> bytes:
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _escape_prefix(text: str) -> str:
    return "".join(
        f"\\u{ord(c):04x}" if ord(c) < 32 or ord(c) in {127, 0x85, 0x2028, 0x2029} else c for c in text
    )


def legacy_syslog_line(event: dict[str, Any], prefix: str) -> bytes:
    return f"{_escape_prefix(prefix).rstrip()} {json.dumps(event, separators=(',', ':'))}".encode("utf-8")


def rfc5424_frame_parts(event: dict[str, Any]) -> tuple[bytes, bytes]:
    """(header before the timestamp, everything after the timestamp)."""

    f = scenario.ROUTE_E_FORMATTER
    pri = 19 * 8 + 5  # local3.notice
    before = f"<{pri}>1 ".encode("ascii")
    after = (
        f" {f['hostname']} {f['app_name']} - {f['tag']} - ".encode("ascii")
        + b"\xef\xbb\xbf"
        + json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    )
    return before, after


# ---------------------------------------------------------------- per-route expected events


# --------------------------------------------------------------- runtime-attached keys
#
# Two behaviours of the scheduler-driven delivery path are modelled here explicitly
# because they are not obvious from the configuration. Both are present unchanged in
# the pre-migration Python implementation (verified with the oracle mode of this
# harness), so they are product behaviour, not data-plane migration effects:
#
# 1. Stream dedup metadata. When stream dedup is enabled, the dedup queue attaches
#    ``__gdc_dedup_key`` (the key field value) and ``__gdc_dedup_queue_id`` (1-based
#    position of the event in its de-duplicated poll batch) to every queued event.
#    The keys are used after delivery to update the dedup registry and are NOT
#    removed before the wire, so every Route delivers them after the transformed
#    payload (they survive the ``__`` stripping of enrichment because they are
#    re-attached after the Route transform).
# 2. Batch classification. With GDC_CLASSIFICATION_ENABLED every Route stamps
#    ``classification_level`` (last key). Sensitive detection runs once per batch on
#    the stream-level events and its findings are shared by all Routes; every batch
#    contains a ``token`` field (secret) and e-mail/phone/ssn/card fields (pii). A
#    Route with a matching explicit rule uses the rule level (Route B: pii ->
#    CONFIDENTIAL); every other Route uses the default mapping, whose maximum here is
#    secret -> RESTRICTED.

# 3. Message prefix ``{{stream.name}}``. The scheduler builds the runtime stream
#    context (app/runners/stream_loader.py) without the stream name, so the
#    placeholder renders as an empty string on scheduler-driven deliveries, while
#    ``{{route.id}}`` and ``{{event.<field>}}`` render normally.
PREFIX_STREAM_NAME_RENDERED = ""

DEDUP_KEY_META = "__gdc_dedup_key"
DEDUP_QUEUE_ID_META = "__gdc_dedup_queue_id"
DEFAULT_CLASSIFICATION_LEVEL = "RESTRICTED"  # secret finding present in every batch
ROUTE_B_CLASSIFICATION_LEVEL = scenario.ROUTE_B_CLASSIFICATION[0]["classification_level"]


def dedup_queue_ids() -> dict[int, int]:
    """seq -> 1-based position inside its de-duplicated poll batch."""

    out: dict[int, int] = {}
    for page in expected_pages():
        for idx, seq in enumerate(page, start=1):
            out[seq] = idx
    return out


def with_runtime_keys(event: dict[str, Any], *, dedup_key: str, queue_id: int) -> dict[str, Any]:
    out = copy.deepcopy(event)
    out[DEDUP_KEY_META] = dedup_key
    out[DEDUP_QUEUE_ID_META] = queue_id
    return out


def expected_route_events(stream_id: int, salt: str) -> dict[str, list[dict[str, Any]]]:
    """Expected delivered events per route, in delivery order (dedup applied, one entry per event)."""

    events = list(dataset.ALL_EVENTS)
    qids = dedup_queue_ids()
    key_field = scenario.STREAM_DEDUP["key_field"]

    def meta(transformed: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
        return with_runtime_keys(transformed, dedup_key=str(source[key_field]), queue_id=qids[source["seq"]])

    def classified(ev: dict[str, Any], level: str) -> dict[str, Any]:
        ev["classification_level"] = level
        return ev

    fm = scenario.STREAM_MAPPING["field_mappings"]
    base = [meta(stream_enrichment(basic_mapping(e, fm)), e) for e in events]
    a = [classified(copy.deepcopy(x), DEFAULT_CLASSIFICATION_LEVEL) for x in base]
    b = []
    for e in events:
        ev = meta(route_b_enrichment(route_b_mapping(e)), e)
        ev = protect(ev, scenario.ROUTE_B_PROTECTION, stream_id, salt)
        b.append(classified(ev, ROUTE_B_CLASSIFICATION_LEVEL))
    c = [classified(meta(stream_enrichment(route_c_mapping(e)), e), DEFAULT_CLASSIFICATION_LEVEL) for e in events]
    d = [
        classified(protect(x, scenario.ROUTE_D_PROTECTION, stream_id, salt), DEFAULT_CLASSIFICATION_LEVEL)
        for x in base
    ]
    e_ = [classified(copy.deepcopy(x), DEFAULT_CLASSIFICATION_LEVEL) for x in base]
    return {"A": a, "B": b, "C": c, "D": d, "E": e_}


def expected_pages() -> list[list[int]]:
    """Source pages (event seqs after dedup) the checkpoint-driven poller must walk through."""

    pages: list[list[int]] = []
    after = 0
    while True:
        seqs = [e["seq"] for e in dataset.page_after(after)]
        if not seqs:
            break
        uniq = list(dict.fromkeys(seqs))
        pages.append(uniq)
        after = max(uniq)
    return pages
