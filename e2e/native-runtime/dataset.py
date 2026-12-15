"""Deterministic source dataset for the Native Runtime E2E.

Shared by the mock HTTP source (fixtures.py) and the independent expected-output
computation (expected.py). Values are chosen to stress the data plane boundary:
integers above 2**53, integers above 2**64, negative big integers, float textual
forms (1e-07, 1.5e+300, -0.0), nulls, nested arrays, non-ASCII text (Hangul,
emoji), JSON escapes, internal ``__`` keys and sensitive values (email, card
number, token, SSN, phone).
"""

from __future__ import annotations

import copy
import json
from typing import Any

EVENT_COUNT = 23
PAGE_SIZE = 5
# seq of the event the source repeats verbatim inside one page (stream dedup must drop it).
DUPLICATED_SEQ = 7

_NAMES = ["홍길동", "Ana María", "Zoë 🚀", "李小龍", "O'Brien \"Bob\""]
_DOMAINS = ["example.com", "corp.example.co.kr", "mail.test"]


def build_event(seq: int) -> dict[str, Any]:
    name = _NAMES[seq % len(_NAMES)]
    has_email = seq % 6 != 5  # every 6th event (seq 5, 11, 17, 23) has a null email
    severity: Any = (seq % 4) + 1
    if seq % 9 == 0:
        severity = None  # lookup key missing / conditional default path
    event: dict[str, Any] = {
        "seq": seq,
        "event_id": f"evt-{seq:04d}",
        "ts": f"2026-12-12T10:{seq // 60:02d}:{seq % 60:02d}Z",
        "severity": severity,
        "user": {
            "name": name,
            "email": f"user{seq}.name@{_DOMAINS[seq % len(_DOMAINS)]}" if has_email else None,
            "ssn": f"900-{seq:02d}-{1000 + seq:04d}",
            "phone": f"+82-10-5555-{seq:04d}",
        },
        "payment": {
            "card": "4111 1111 1111 " + f"{1000 + seq:04d}",
            "amount": round(1234.5 + seq * 0.25, 2),
            "currency": "KRW",
        },
        "auth": {"token": f"tok_live_{seq:04d}_a1b2c3d4e5f6", "scheme": "Bearer"},
        "counters": {
            "big": 9007199254740993 + seq,  # > 2**53
            "huge": 123456789012345678901234567890 + seq,  # > 2**64
            "neg_huge": -18446744073709551617 - seq,
            "tiny": 1e-7,
            "large": 1.5e300,
            "neg_zero": -0.0,
            "pi": 3.141592653589793,
            "ratio": seq / 3,
            "whole_float": 100.0,
        },
        "tags": ["alpha", "한글", "🚀", None, seq],
        "nested": {
            "items": [
                {"k": seq, "v": [1, 2, {"deep": None, "ok": True}], "__dbg": "internal"},
                {"k": seq * 2, "v": []},
            ],
            "empty": {},
        },
        "message": f"User {name} logged in from 10.0.{seq % 3}.{seq} status=OK code=E{seq:03d} 🚀",
        "text_escapes": "quote\" backslash\\ tab\t newline\n ctrl\u0001 del\u007f nbsp  lsep  end",
        "nullable": None,
        "flags": {"ok": True, "bad": False},
    }
    return event


ALL_EVENTS: list[dict[str, Any]] = [build_event(seq) for seq in range(1, EVENT_COUNT + 1)]


def page_after(after_seq: int, limit: int = PAGE_SIZE) -> list[dict[str, Any]]:
    """Events with seq > after_seq (at most ``limit``); repeats DUPLICATED_SEQ once in its page."""

    selected = [copy.deepcopy(e) for e in ALL_EVENTS if e["seq"] > after_seq][:limit]
    for idx, event in enumerate(selected):
        if event["seq"] == DUPLICATED_SEQ:
            selected.insert(idx + 1, copy.deepcopy(event))
            break
    return selected


def page_body(after_seq: int) -> bytes:
    items = page_after(after_seq)
    doc = {
        "meta": {"count": len(items), "after_seq": after_seq, "source": "native-runtime-e2e"},
        "data": {"items": items},
    }
    # ensure_ascii=False: the source sends raw UTF-8, Python float repr, exact big ints.
    return json.dumps(doc, ensure_ascii=False).encode("utf-8")
