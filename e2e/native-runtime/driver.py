"""Native Runtime E2E driver: configure through the public API, let the scheduler run,
then verify captured wire bytes against expected.py.

stdlib + psycopg2 (already a product requirement) only. Environment:
  GDC_SEED_ADMIN_PASSWORD   bootstrap admin password (rotated via /auth/change-password)
  NRE_ADMIN_NEW_PASSWORD    password set by the rotation
  GDC_PROTECTION_HASH_SALT  same value the product runs with (expected hash digests)
  DATABASE_URL              product catalog (read-only checks: checkpoints, delivery_logs)
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dataset  # noqa: E402
import expected  # noqa: E402
import scenario  # noqa: E402


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Api:
    def __init__(self, base: str, *, ca: str | None = None) -> None:
        self.base = base.rstrip("/")
        self.token: str | None = None
        self.opener = None
        if ca is not None:
            if not self.base.startswith("https://"):
                raise ValueError("verified TLS requires HTTPS")
            self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=ca)),NoRedirect())

    def call(self, method: str, path: str, body: Any = None, *, ok: tuple[int, ...] = (200, 201)) -> Any:
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            opening = self.opener.open if self.opener is not None else urllib.request.urlopen
            with opening(req, timeout=60) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        if status not in ok:
            # Attach mode never forwards server response bodies in errors.
            raise RuntimeError(f"{method} {path} -> {status}" if self.opener is not None
                               else f"{method} {path} -> {status}: {raw[:2000]!r}")
        return json.loads(raw) if raw else None


def login(api: Api) -> None:
    seed_pw = os.environ["GDC_SEED_ADMIN_PASSWORD"]
    new_pw = os.environ["NRE_ADMIN_NEW_PASSWORD"]
    api.token = None
    tok = api.call("POST", "/api/v1/auth/login", {"username": "admin", "password": seed_pw})
    api.token = tok["access_token"]
    api.call(
        "POST",
        "/api/v1/auth/change-password",
        {"current_password": seed_pw, "new_password": new_pw, "confirm_new_password": new_pw},
    )
    api.token = None
    tok = api.call("POST", "/api/v1/auth/login", {"username": "admin", "password": new_pw})
    api.token = tok["access_token"]


def configure(api: Api, args: argparse.Namespace) -> dict[str, Any]:
    ids: dict[str, Any] = {}
    con = api.call(
        "POST",
        "/api/v1/connectors/",
        {
            "name": "nre-connector",
            "auth_type": "bearer",
            "base_url": args.source_url,
            "bearer_token": scenario.SOURCE_BEARER,
        },
    )
    ids["connector_id"], ids["source_id"] = int(con["id"]), int(con["source_id"])
    stream = api.call(
        "POST",
        "/api/v1/streams/",
        {
            "name": scenario.STREAM_NAME,
            "connector_id": ids["connector_id"],
            "source_id": ids["source_id"],
            "stream_type": "HTTP_API_POLLING",
            "config_json": scenario.STREAM_CONFIG,
            "polling_interval": scenario.POLLING_INTERVAL,
            "enabled": False,
            "status": "STOPPED",
            "rate_limit_json": {"max_requests": 1000, "per_seconds": 60},
        },
    )
    sid = ids["stream_id"] = int(stream["id"])
    api.call("POST", f"/api/v1/runtime/mappings/stream/{sid}/save", scenario.STREAM_MAPPING)
    api.call("POST", f"/api/v1/runtime/enrichments/stream/{sid}/save", scenario.STREAM_ENRICHMENT)
    api.call("PUT", f"/api/v1/runtime/streams/{sid}/deduplication", scenario.STREAM_DEDUP)

    def dest(name: str, dtype: str, cfg: dict[str, Any]) -> int:
        out = api.call(
            "POST",
            "/api/v1/destinations/",
            {"name": name, "destination_type": dtype, "config_json": cfg, "rate_limit_json": {"max_events": 10000, "per_seconds": 1}},
        )
        return int(out["id"])

    hook = args.webhook_url.rstrip("/")
    dests = {
        "A": dest("nre-webhook-a", "WEBHOOK_POST", {"url": f"{hook}/hook/a", "retry_count": 0, "retry_backoff_seconds": 0.1}),
        "B": dest(
            "nre-webhook-b",
            "WEBHOOK_POST",
            {"url": f"{hook}/hook/b", "retry_count": 0, "retry_backoff_seconds": 0.1, "payload_mode": "BATCH_JSON_ARRAY", "batch_size": 3},
        ),
        "C": dest("nre-syslog-tcp", "SYSLOG_TCP", {"host": "127.0.0.1", "port": args.tcp_port, "protocol": "tcp"}),
        "D": dest("nre-syslog-udp", "SYSLOG_UDP", {"host": "127.0.0.1", "port": args.udp_port, "protocol": "udp"}),
        "E": dest(
            "nre-syslog-tls",
            "SYSLOG_TLS",
            {
                "host": "127.0.0.1",
                "port": args.tls_port,
                "protocol": "tls",
                "tls_enabled": True,
                "tls_verify_mode": "strict",
                "tls_ca_cert_path": str(Path(args.tls_ca).resolve()),
            },
        ),
    }
    ids["destinations"] = dests
    formatters = {"A": None, "B": None, "C": scenario.ROUTE_C_FORMATTER, "D": scenario.ROUTE_D_FORMATTER, "E": scenario.ROUTE_E_FORMATTER}
    routes: dict[str, int] = {}
    for key in scenario.ROUTES:
        body: dict[str, Any] = {
            "stream_id": sid,
            "destination_id": dests[key],
            "name": f"nre-route-{key.lower()}",
            "enabled": True,
            "failure_policy": "LOG_AND_CONTINUE",
            "rate_limit_json": {"max_events": 10000, "per_seconds": 1},
        }
        if formatters[key]:
            body["formatter_config_json"] = formatters[key]
        routes[key] = int(api.call("POST", "/api/v1/routes/", body)["id"])
    ids["routes"] = routes

    rb, rc, rd = routes["B"], routes["C"], routes["D"]
    api.call("POST", f"/api/v1/runtime/routes/{rb}/mapping-ui/save", {"inherit": False, "mapping": scenario.ROUTE_B_MAPPING})
    api.call("POST", f"/api/v1/runtime/routes/{rb}/enrichment-ui/save", {"inherit": False, "enrichment": scenario.ROUTE_B_ENRICHMENT})
    api.call("PUT", f"/api/v1/runtime/routes/{rb}/protection-rules", {"rules": scenario.ROUTE_B_PROTECTION})
    api.call("PUT", f"/api/v1/runtime/routes/{rb}/classification-rules", {"rules": scenario.ROUTE_B_CLASSIFICATION})
    api.call("POST", f"/api/v1/runtime/routes/{rc}/mapping-ui/save", {"inherit": False, "mapping": scenario.ROUTE_C_MAPPING})
    api.call("PUT", f"/api/v1/runtime/routes/{rd}/protection-rules", {"rules": scenario.ROUTE_D_PROTECTION})

    ids["effective"] = {
        key: {
            "transform": api.call("GET", f"/api/v1/runtime/routes/{rid}/transform/effective"),
            "protection_rules": api.call("GET", f"/api/v1/runtime/routes/{rid}/protection-rules")["rule_count"],
            "classification_rules": api.call("GET", f"/api/v1/runtime/routes/{rid}/classification-rules")["rule_count"],
        }
        for key, rid in routes.items()
    }
    return ids


# ---------------------------------------------------------------- capture parsing


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="ascii").splitlines() if line.strip()]


def captured(capture: Path) -> dict[str, list[dict[str, Any]]]:
    """Wire messages per route: {"raw": bytes, ...}."""

    out: dict[str, list[dict[str, Any]]] = {k: [] for k in scenario.ROUTES}
    for rec in _read_jsonl(capture / "webhook.jsonl"):
        key = "A" if rec["path"] == "/hook/a" else "B" if rec["path"] == "/hook/b" else None
        if key:
            out[key].append({"raw": base64.b64decode(rec["b64"]), "headers": rec["headers"]})
    # TCP: newline-delimited per connection
    streams: dict[int, bytes] = {}
    for rec in _read_jsonl(capture / "syslog_tcp.jsonl"):
        streams[rec["conn"]] = streams.get(rec["conn"], b"") + base64.b64decode(rec["b64"])
    for conn in sorted(streams):
        data = streams[conn]
        lines = data.split(b"\n")
        if lines and lines[-1] != b"":
            out["C"].append({"raw": lines[-1], "error": "unterminated TCP line"})
        for line in lines[:-1]:
            out["C"].append({"raw": line})
    for rec in _read_jsonl(capture / "syslog_udp.jsonl"):
        out["D"].append({"raw": base64.b64decode(rec["b64"])})
    # TLS: RFC 5425 octet counting per connection
    tls: dict[int, bytes] = {}
    for rec in _read_jsonl(capture / "syslog_tls.jsonl"):
        tls[rec["conn"]] = tls.get(rec["conn"], b"") + base64.b64decode(rec["b64"])
    for conn in sorted(tls):
        data = tls[conn]
        pos = 0
        while pos < len(data):
            sp = data.find(b" ", pos)
            if sp < 0 or not data[pos:sp].isdigit():
                out["E"].append({"raw": data[pos:], "error": "bad octet-count framing"})
                break
            n = int(data[pos:sp])
            msg = data[sp + 1 : sp + 1 + n]
            if len(msg) != n:
                out["E"].append({"raw": msg, "error": "truncated frame"})
                break
            out["E"].append({"raw": msg, "frame_len": n})
            pos = sp + 1 + n
    return out


def delivered_event_count(key: str, msgs: list[dict[str, Any]]) -> int:
    if key == "B":
        total = 0
        for m in msgs:
            try:
                body = json.loads(m["raw"])
                total += len(body) if isinstance(body, list) else 1
            except ValueError:
                total += 1
        return total
    return len(msgs)


# ---------------------------------------------------------------- verification


class Checks:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, name: str, ok: bool, detail: Any = None) -> bool:
        self.items.append({"check": name, "ok": bool(ok), "detail": detail})
        print(("PASS " if ok else "FAIL ") + name + ("" if ok or detail is None else f" :: {str(detail)[:600]}"))
        return ok

    @property
    def failed(self) -> list[dict[str, Any]]:
        return [c for c in self.items if not c["ok"]]


def _first_diff(a: bytes, b: bytes) -> dict[str, Any]:
    idx = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return {
        "offset": idx,
        "expected": a[max(0, idx - 60) : idx + 80].decode("utf-8", "replace"),
        "actual": b[max(0, idx - 60) : idx + 80].decode("utf-8", "replace"),
        "expected_len": len(a),
        "actual_len": len(b),
    }


def verify(ids: dict[str, Any], capture: Path, checks: Checks) -> dict[str, Any]:
    sid = int(ids["stream_id"])
    salt = os.environ["GDC_PROTECTION_HASH_SALT"]
    exp = expected.expected_route_events(sid, salt)
    got = captured(capture)
    pages = expected.expected_pages()
    summary: dict[str, Any] = {}

    # Route A: one JSON object per POST
    want_a = [expected.webhook_json(e) for e in exp["A"]]
    # Route B: JSON arrays of <=3 events, chunked inside each poll batch
    want_b: list[bytes] = []
    pos = 0
    for page in pages:
        batch = exp["B"][pos : pos + len(page)]
        pos += len(page)
        for i in range(0, len(batch), 3):
            want_b.append(expected.webhook_json(batch[i : i + 3]))
    rid_c = ids["routes"]["C"]
    want_c = [
        expected.legacy_syslog_line(
            e,
            scenario.ROUTE_C_FORMATTER["message_prefix_template"]
            .replace("{{stream.name}}", expected.PREFIX_STREAM_NAME_RENDERED)
            .replace("{{route.id}}", str(rid_c))
            .replace("{{event.id}}", str(e["id"]))
            .replace("{{event.esc}}", str(e["esc"])),
        )
        for e in exp["C"]
    ]
    want_d = [expected.legacy_syslog_line(e, "<134> gdc generic-connector event:") for e in exp["D"]]
    wants = {"A": want_a, "B": want_b, "C": want_c, "D": want_d}

    for key in scenario.ROUTES:
        msgs = got[key]
        errors = [m for m in msgs if m.get("error")]
        checks.add(f"route {key}: wire framing intact", not errors, errors[:2] and [e["error"] for e in errors[:2]])
        raws = [m["raw"] for m in msgs]
        if key == "E":
            ts_re = re.compile(rb"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")
            mism = []
            for idx, (ev, raw) in enumerate(zip(exp["E"], raws)):
                before, after = expected.rfc5424_frame_parts(ev)
                ok = raw.startswith(before) and raw.endswith(after)
                stamp = raw[len(before) : len(raw) - len(after)] if ok else b""
                if not (ok and ts_re.match(stamp)):
                    mism.append({"index": idx, **_first_diff(before + b"<TS>" + after, raw)})
            checks.add(f"route {key}: {len(raws)} RFC 5424 frames byte-exact (timestamp excluded)", not mism and len(raws) == len(exp["E"]), mism[:2] or {"expected": len(exp["E"]), "got": len(raws)})
            summary[key] = {"messages": len(raws), "events": len(raws), "expected_events": len(exp["E"])}
            continue
        want = wants[key]
        mism = [{"index": i, **_first_diff(w, r)} for i, (w, r) in enumerate(zip(want, raws)) if w != r]
        checks.add(
            f"route {key}: {len(raws)} messages byte-exact vs expected {len(want)}",
            not mism and len(raws) == len(want),
            mism[:2] or {"expected": len(want), "got": len(raws)},
        )
        summary[key] = {
            "messages": len(raws),
            "events": delivered_event_count(key, msgs),
            "expected_messages": len(want),
            "expected_events": len(exp[key]),
            "mismatches": len(mism),
        }

    # no loss / no duplicates by event identity
    for key in scenario.ROUTES:
        idents: list[str] = []
        for m in got[key]:
            raw = m["raw"]
            for match in re.finditer(rb'"(?:event_id|id)":"(evt-\d{4})"', raw):
                idents.append(match.group(1).decode())
        want_ids = [e["event_id"] for e in dataset.ALL_EVENTS]
        checks.add(f"route {key}: each of {len(want_ids)} events delivered exactly once", sorted(idents) == sorted(want_ids), {"got": len(idents), "dupes": sorted({i for i in idents if idents.count(i) > 1})})

    # E-118: independently inspect the actual received JSON root keys. The
    # scenario's legacy prefixes contain no opening JSON brace; RFC 5424
    # carries a BOM immediately before the JSON body. Never ignore metadata
    # when comparing complete wire bytes above.
    for key in scenario.ROUTES:
        leaked = set()
        parse_errors = 0
        decoded_count = 0
        for msg in got[key]:
            raw = msg["raw"]
            try:
                if key == "E":
                    _, payload = raw.split(b"\xef\xbb\xbf", 1)
                elif key in ("C", "D"):
                    payload = raw[raw.index(b"{"):]
                else:
                    payload = raw
                decoded = json.loads(payload)
                events = decoded if key == "B" else [decoded]
                if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
                    raise ValueError("expected event objects")
                decoded_count += len(events)
                for event in events:
                    leaked.update(k for k in event if k.startswith("__gdc_") or k in {
                        "gdc_db_watermark", "gdc_db_order_value",
                    })
            except (ValueError, UnicodeError):
                parse_errors += 1
        checks.add(
            f"route {key}: no internal runtime metadata on wire",
            not leaked and not parse_errors and decoded_count == dataset.EVENT_COUNT,
            {"keys": sorted(leaked), "parse_errors": parse_errors, "events": decoded_count},
        )

    # headers
    a_ct = {m["headers"].get("content-type") for m in got["A"]}
    checks.add("route A: Content-Type application/json", a_ct == {"application/json"}, a_ct)
    lens_ok = all(int(m["headers"].get("content-length", -1)) == len(m["raw"]) for m in got["A"] + got["B"])
    checks.add("webhook Content-Length equals body length", lens_ok)

    # masking isolation: raw sensitive values must not appear on protected routes; must appear on others
    raw_cards = [e["payment"]["card"] for e in dataset.ALL_EVENTS]
    raw_tokens = [e["auth"]["token"] for e in dataset.ALL_EVENTS]
    raw_emails = [e["user"]["email"] for e in dataset.ALL_EVENTS if e["user"]["email"]]
    blob = {k: b"\n".join(m["raw"] for m in got[k]).decode("utf-8", "replace") for k in scenario.ROUTES}
    checks.add("route B: no raw card/token/email/ssn on wire", not any(v in blob["B"] for v in raw_cards + raw_tokens + raw_emails) and "900-" not in blob["B"])
    checks.add("route D: no raw token/email on wire", not any(v in blob["D"] for v in raw_tokens + raw_emails))
    checks.add("routes A/E: unprotected values intact", all(v in blob["A"] and v in blob["E"] for v in raw_tokens + raw_emails + raw_cards))
    checks.add(
        "routes A/D/E: unmapped sensitive fields protected automatically",
        not any(e["user"][name] in blob[k] for e in dataset.ALL_EVENTS for name in ("ssn", "phone") for k in "ADE"),
    )
    levels = {k: sorted(set(re.findall(r'"classification_level":"([A-Z]+)"', blob[k]))) for k in scenario.ROUTES}
    want_levels = {k: [expected.ROUTE_B_CLASSIFICATION_LEVEL if k == "B" else expected.DEFAULT_CLASSIFICATION_LEVEL] for k in scenario.ROUTES}
    checks.add(
        "classification: route B uses its rule level, other routes the default from shared findings",
        levels == want_levels,
        {"got": levels, "expected": want_levels},
    )
    return {"routes": summary, "pages": pages}


def db_checks(ids: dict[str, Any], checks: Checks) -> dict[str, Any]:
    import psycopg2  # product requirement

    sid = int(ids["stream_id"])
    out: dict[str, Any] = {}
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    try:
        conn.set_session(readonly=True)
        cur = conn.cursor()
        cur.execute("SELECT checkpoint_type, checkpoint_value_json FROM checkpoints WHERE stream_id=%s", (sid,))
        row = cur.fetchone()
        out["checkpoint"] = {"type": row[0], "value": row[1]} if row else None
        last = (row[1] or {}).get("last_success_event") if row else None
        checks.add("checkpoint advanced to the last event (seq 23)", isinstance(last, dict) and last.get("seq") == dataset.EVENT_COUNT, out["checkpoint"])
        cur.execute(
            "SELECT stage, route_id, count(*) FROM delivery_logs WHERE stream_id=%s GROUP BY stage, route_id ORDER BY stage, route_id",
            (sid,),
        )
        out["delivery_log_stage_counts"] = [{"stage": s, "route_id": r, "count": c} for s, r, c in cur.fetchall()]
        stages = {d["stage"] for d in out["delivery_log_stage_counts"]}
        per_route = {d["route_id"] for d in out["delivery_log_stage_counts"] if d["stage"] == "route_send_success"}
        checks.add("delivery_logs: route_send_success recorded for every route", set(ids["routes"].values()) <= per_route, out["delivery_log_stage_counts"])
        checks.add("delivery_logs: run_complete recorded", "run_complete" in stages, sorted(stages))
        bad = [d for d in out["delivery_log_stage_counts"] if "fail" in d["stage"] or "error" in d["stage"]]
        checks.add("delivery_logs: no failure stages", not bad, bad)
    finally:
        conn.close()
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", required=True)
    ap.add_argument("--api-ca", help="Trusted HTTPS CA; disables proxy and redirects")
    ap.add_argument("--capture", required=True)
    ap.add_argument("--evidence", required=True)
    ap.add_argument("--source-url", required=True)
    ap.add_argument("--webhook-url", required=True)
    ap.add_argument("--tcp-port", type=int, required=True)
    ap.add_argument("--udp-port", type=int, required=True)
    ap.add_argument("--tls-port", type=int, required=True)
    ap.add_argument("--tls-ca", required=True)
    ap.add_argument("--timeout", type=float, default=240.0)
    ap.add_argument(
        "--compare-with",
        help="evidence dir of another run (e.g. the pre-migration oracle); adds a per-route identical-bytes check",
    )
    args = ap.parse_args()
    capture, evidence = Path(args.capture), Path(args.evidence)
    checks = Checks()
    report: dict[str, Any] = {"started": time.time()}

    api = Api(args.api, ca=args.api_ca)
    login(api)
    ids = configure(api, args)
    report["ids"] = ids
    sid = ids["stream_id"]
    api.call("POST", f"/api/v1/streams/{sid}/start")
    started = time.time()

    exp_counts = {"A": 23, "B": 23, "C": 23, "D": 23, "E": 23}
    done_at = None
    while time.time() - started < args.timeout:
        got = captured(capture)
        counts = {k: delivered_event_count(k, got[k]) for k in scenario.ROUTES}
        served_all = any(r["after_seq"] == str(dataset.EVENT_COUNT) for r in _read_jsonl(capture / "source_requests.jsonl"))
        if served_all and all(counts[k] >= exp_counts[k] for k in counts):
            done_at = done_at or time.time()
            if time.time() - done_at > 3 * scenario.POLLING_INTERVAL:  # settle: catch late duplicates
                break
        time.sleep(1)
    report["elapsed_seconds"] = round(time.time() - started, 1)
    api.call("POST", f"/api/v1/streams/{sid}/stop")
    time.sleep(2)

    requests = _read_jsonl(capture / "source_requests.jsonl")
    report["source_requests"] = [{k: r[k] for k in ("after_seq", "served_seqs", "status")} for r in requests]
    checks.add("source called with Bearer auth", all(r.get("authorization") == f"Bearer {scenario.SOURCE_BEARER}" for r in requests), {r.get("authorization") for r in requests})
    afters = [r["after_seq"] for r in requests]
    walked = ["0", "5", "10", "15", "20", "23"]
    checks.add("checkpoint drove source paging 0,5,10,15,20,23", afters[: len(walked)] == walked and set(afters) <= set(walked), afters[:12])

    report["verify"] = verify(ids, capture, checks)
    report["db"] = db_checks(ids, checks)
    report["metrics"] = api.call("GET", f"/api/v1/runtime/streams/{sid}/metrics?window=24h")
    kpis = (report["metrics"] or {}).get("kpis") or {}
    checks.add("runtime metrics API reports deliveries", int(kpis.get("delivered_last_hour") or 0) > 0 or int(kpis.get("events_last_hour") or 0) > 0, kpis)
    logs_page = api.call("GET", f"/api/v1/runtime/logs/page?stream_id={sid}&limit=50")
    items = logs_page.get("items") or logs_page.get("logs") or []
    checks.add("runtime logs API returns delivery logs", bool(items), len(items))

    if args.compare_with:
        import compare  # noqa: PLC0415

        cmp = compare.compare(Path(args.compare_with), evidence, db_b=report["db"])
        (evidence / "compare.json").write_text(json.dumps(cmp, indent=2), encoding="utf-8")
        report["compare_with"] = {"evidence": args.compare_with, "normalised": cmp["normalised"]}
        checks.add(
            f"delivery_logs stage/route counts identical to {Path(args.compare_with).name}",
            cmp["delivery_log_stages"]["identical"],
            {"a": cmp["delivery_log_stages"]["a"], "b": cmp["delivery_log_stages"]["b"]},
        )
        for key, r in cmp["routes"].items():
            checks.add(
                f"route {key}: {r['messages_b']} messages identical to {Path(args.compare_with).name} ({r['messages_a']})",
                r["identical"],
                r["first_differences"][:1] or {"a": r["messages_a"], "b": r["messages_b"]},
            )

    report["checks"] = checks.items
    report["failed"] = len(checks.failed)
    (evidence / "report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"\n{len(checks.items) - len(checks.failed)}/{len(checks.items)} checks passed")
    return 1 if checks.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
