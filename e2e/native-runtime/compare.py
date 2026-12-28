"""Cross-run comparison of delivered wire bytes (optional oracle mode).

Compares the per-Route messages captured by two Native Runtime E2E runs, e.g. the
pre-migration Python implementation (oracle) and the Rust data-plane build:

    python3 -I e2e/native-runtime/compare.py <evidence-dir-A> <evidence-dir-B> [--json OUT]

Only inherently time- or run-dependent bytes are normalised:

* the RFC 5424 TIMESTAMP header field of Route E (current time at send);
* ``sha256:<hex>`` protection digests, and only when the two runs used different
  hash salts (each run's digests are verified exactly against its own salt by the
  independent expected model; run the two runs with the same
  ``NRE_PROTECTION_HASH_SALT`` to compare digests byte-for-byte as well).

Everything else (key order, number text, escapes, batching, framing, prefixes) must
be identical. The delivery_logs stage/route counts of both runs are compared too,
except the per-poll stages whose count depends on how many idle polls happened. Exit code 0 when every Route matches, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scenario  # noqa: E402
from driver import captured  # noqa: E402

_RFC5424_TS = re.compile(rb"^(<\d{1,3}>1 )(\S+)( )")
_DIGEST = re.compile(rb"sha256:[0-9a-f]{64}")


def _meta(evidence: Path) -> dict[str, Any]:
    path = evidence / "run-meta.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _normalise(key: str, raw: bytes, *, digests: bool) -> bytes:
    if key == "E":
        raw = _RFC5424_TS.sub(rb"\1<TIMESTAMP>\3", raw, count=1)
    if digests:
        raw = _DIGEST.sub(b"sha256:<DIGEST>", raw)
    return raw


# Per-poll stages: how many idle polls (no new events) fit between the last page and
# the stream stop depends on wall-clock timing, not on the data plane.
_POLL_CADENCE_STAGES = frozenset({"run_started", "run_complete", "source_fetch", "parse", "no_events"})


def _stage_counts(db: dict[str, Any] | None) -> list[Any] | None:
    if not db or db.get("delivery_log_stage_counts") is None:
        return None
    return [d for d in db["delivery_log_stage_counts"] if d.get("stage") not in _POLL_CADENCE_STAGES]


def _report_db(evidence: Path) -> dict[str, Any] | None:
    path = evidence / "report.json"
    return json.loads(path.read_text(encoding="utf-8")).get("db") if path.exists() else None


def compare(evidence_a: Path, evidence_b: Path, *, db_b: dict[str, Any] | None = None) -> dict[str, Any]:
    salt_a = _meta(evidence_a).get("hash_salt_fingerprint")
    salt_b = _meta(evidence_b).get("hash_salt_fingerprint")
    normalise_digests = not (salt_a and salt_a == salt_b)
    got_a = captured(evidence_a / "capture")
    got_b = captured(evidence_b / "capture")
    routes: dict[str, Any] = {}
    for key in scenario.ROUTES:
        msgs_a = [_normalise(key, m["raw"], digests=normalise_digests) for m in got_a[key]]
        msgs_b = [_normalise(key, m["raw"], digests=normalise_digests) for m in got_b[key]]
        diffs = []
        for idx, (x, y) in enumerate(zip(msgs_a, msgs_b)):
            if x != y:
                off = next((i for i, (p, q) in enumerate(zip(x, y)) if p != q), min(len(x), len(y)))
                diffs.append(
                    {
                        "index": idx,
                        "offset": off,
                        "a": x[max(0, off - 60) : off + 80].decode("utf-8", "replace"),
                        "b": y[max(0, off - 60) : off + 80].decode("utf-8", "replace"),
                        "a_len": len(x),
                        "b_len": len(y),
                    }
                )
        routes[key] = {
            "messages_a": len(msgs_a),
            "messages_b": len(msgs_b),
            "bytes_a": sum(len(m) for m in msgs_a),
            "bytes_b": sum(len(m) for m in msgs_b),
            "identical": not diffs and len(msgs_a) == len(msgs_b) and len(msgs_a) > 0,
            "first_differences": diffs[:3],
            "differing_messages": len(diffs),
        }
    stages_a = _stage_counts(_report_db(evidence_a))
    stages_b = _stage_counts(db_b if db_b is not None else _report_db(evidence_b))
    return {
        "a": str(evidence_a),
        "b": str(evidence_b),
        "normalised": ["route E RFC 5424 TIMESTAMP"]
        + (["sha256 protection digests (different per-run hash salts)"] if normalise_digests else []),
        "routes": routes,
        # delivery_logs stage/route counts (same fresh catalog ids in both runs), poll-cadence
        # stages excluded
        "delivery_log_stages": {
            "identical": stages_a is not None and stages_a == stages_b,
            "a": stages_a,
            "b": stages_b,
        },
        "identical": all(r["identical"] for r in routes.values()) and stages_a == stages_b,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("evidence_a")
    ap.add_argument("evidence_b")
    ap.add_argument("--json", help="write the comparison result here")
    args = ap.parse_args()
    result = compare(Path(args.evidence_a), Path(args.evidence_b))
    for key, r in result["routes"].items():
        state = "IDENTICAL" if r["identical"] else "DIFFERENT"
        print(f"route {key}: {state} ({r['messages_a']} vs {r['messages_b']} messages, {r['bytes_a']} vs {r['bytes_b']} bytes)")
        for d in r["first_differences"]:
            print(f"  message {d['index']} offset {d['offset']}:\n    a: {d['a']!r}\n    b: {d['b']!r}")
    print("delivery_logs stage counts: " + ("IDENTICAL" if result["delivery_log_stages"]["identical"] else "DIFFERENT"))
    print("normalised: " + "; ".join(result["normalised"]))
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=2), encoding="utf-8")
    return 0 if result["identical"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
