"""Bounded synthetic mapping-heavy actual HTTP/PostgreSQL experiment (#466)."""
from __future__ import annotations

import cProfile
import hashlib
import json
import os
import pstats
import resource
import re
import sys
import statistics
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import httpx
from sqlalchemy import event as sa_event
from sqlalchemy.orm import Session
from app.database import engine as runtime_engine

from app.checkpoints.models import Checkpoint
from app.config import settings
from app.delivery.connection_pool import invalidate_httpx_client
from app.delivery.webhook_sender import WebhookSender
from app.destinations.models import Destination
from app.logs.models import DeliveryLog
from app.route_transform.models import RouteMapping, RouteEnrichment
from app.runners.stream_loader import load_stream_context
from tests.test_stream_runner_e2e import _FakePoller, _build_runner, _seed_stream_runtime

EVENTS = 16
BATCHES = 5


def fixture_event(sequence, j):
    return {
        "id": f"b{sequence:02d}-e{j:02d}",
        "message": "한글🛡" + "X" * 512,
        "vendor": "fixture",
        "fields": {f"f{k}": {"v": 2**60 + j*100 + k, "keep": [k, None, {}]}
                   for k in range(24)},
        "records": [{"tag": f"tag-{k}", "keep": k} for k in range(3)],
        "literal.key": j,
        "untouched": {"empty": [], "nested": [{"a": None}, {}]},
    }


def chosen(route):
    return [(route * 3 + k) % 24 for k in range(12)]


def mapping(route):
    return {
        "event_id": "$.id", "message": "$.message", "vendor": "$.vendor",
        **{f"r{route}_f{k}": f"$.fields.f{k}.v" for k in chosen(route)},
        "first_tag": "$.records[*].tag", "last_tag": "$.records[-1].tag",
        "literal": "$['literal.key']", "missing": "$.does_not_exist",
        "unmapped_fields_policy": "pass_through",
    }


def expected(sequence, j, route):
    # Independent expected values, not a call to the mapping implementation.
    event = fixture_event(sequence, j)
    fields = event["fields"]
    projected = {f"r{route}_f{k}": fields[f"f{k}"].pop("v") for k in chosen(route)}
    return {
        "event_id": event["id"], "message": event["message"], "vendor": "fixture",
        **projected, "first_tag": "tag-0", "last_tag": "tag-2", "literal": j,
        "missing": None, "fields": fields,
        "records": [{"keep": 0}, {"tag": "tag-1", "keep": 1}, {"keep": 2}],
        "untouched": event["untouched"], "route_tag": f"route-{route}",
        "classification_level": "INTERNAL",
    }


def digest(payload):
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


@pytest.mark.parametrize("route_count", [1, 2, 5])
def test_mapping_heavy_http_postgres(db_session: Session, monkeypatch, route_count):
    monkeypatch.setattr(settings, "GDC_ROUTE_PROCESSING_ENABLED", True)
    receipts = []
    connections = set()
    keepalive = os.environ.get("CPERF_HTTP_KEEPALIVE") == "1"
    class Receiver(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1" if keepalive else "HTTP/1.0"
        def do_POST(self):
            connections.add(self.client_address)
            route = int(self.path.rsplit("/", 1)[-1])
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            receipts.append((route, payload))
            if route == 1:
                time.sleep(0.003)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    urls = []
    db_metrics = {}
    stage_metrics = {}
    http_metrics = {}
    attached = []
    def add_metric(target, key, elapsed):
        row = target.setdefault(key, {"calls": 0, "seconds": 0.0})
        row["calls"] += 1
        row["seconds"] += elapsed

    def before_sql(conn, cursor, statement, parameters, context, executemany):
        context._cperf_started = time.perf_counter()

    def after_sql(conn, cursor, statement, parameters, context, executemany):
        # Record statement class and first table only, never parameters or payloads.
        match = re.search(r"\b(?:FROM|INTO|UPDATE|JOIN)\s+([a-zA-Z_][a-zA-Z0-9_]*)", statement, re.I)
        key = statement.split(None, 1)[0].upper() + ":" + (match.group(1) if match else "-")
        add_metric(db_metrics, key, time.perf_counter()-context._cperf_started)

    def timed(original, kind):
        def wrapped(fn):
            key = kind + ":" + sys._getframe(1).f_code.co_name
            started = time.perf_counter()
            try:
                return original(fn)
            finally:
                add_metric(stage_metrics, key, time.perf_counter()-started)
        return wrapped

    try:
        seed = _seed_stream_runtime(db_session, failure_policies=["LOG_AND_CONTINUE"]*route_count)
        for idx, (rid, did) in enumerate(zip(seed["route_ids"], seed["destination_ids"])):
            db_session.add(RouteMapping(route_id=rid, field_mappings_json=mapping(idx)))
            db_session.add(RouteEnrichment(route_id=rid, enrichment_json={"route_tag": f"route-{idx}"}))
            dest = db_session.get(Destination, did)
            url = f"http://127.0.0.1:{server.server_port}/ingest/{idx}"
            urls.append(url)
            dest.config_json = {"url": url, "payload_mode": "BATCH_JSON_ARRAY",
                                "batch_size": EVENTS, "timeout_seconds": 5, "retry_count": 0}
        db_session.commit()
        poller = _FakePoller()
        runner = _build_runner(poller=poller, webhook_sender=WebhookSender())
        # Prebuild inputs and expected values outside the timed section.
        batches = [[fixture_event(s, j) for j in range(EVENTS)] for s in range(BATCHES)]
        expected_batches = {(s, r): [expected(s, j, r) for j in range(EVENTS)]
                            for s in range(BATCHES) for r in range(route_count)}
        profile = cProfile.Profile() if os.environ.get("CPERF_PROFILE") == "1" else None
        if os.environ.get("CPERF_DB_PROFILE") == "1":
            for engine in {runtime_engine, db_session.get_bind()}:
                sa_event.listen(engine, "before_cursor_execute", before_sql)
                sa_event.listen(engine, "after_cursor_execute", after_sql)
                attached.append(engine)
            monkeypatch.setattr(runner, "_db_read", timed(runner._db_read, "read"))
            monkeypatch.setattr(runner, "_db_write", timed(runner._db_write, "write"))
        if os.environ.get("CPERF_HTTP_PROFILE") == "1":
            from app.delivery import webhook_sender
            from httpx import _content
            def http_timed(original, key):
                def wrapped(*args, **kwargs):
                    started = time.perf_counter()
                    try:
                        return original(*args, **kwargs)
                    finally:
                        add_metric(http_metrics, key, time.perf_counter()-started)
                return wrapped
            monkeypatch.setattr(WebhookSender, "send", http_timed(WebhookSender.send, "sender"))
            monkeypatch.setattr(webhook_sender, "get_httpx_client",
                                http_timed(webhook_sender.get_httpx_client, "pool_get"))
            monkeypatch.setattr(httpx.Client, "post", http_timed(httpx.Client.post, "post"))
            monkeypatch.setattr(_content, "encode_json", http_timed(_content.encode_json, "encode_json"))
        cpu_before = time.process_time()
        wall_before = time.perf_counter()
        latencies = []
        scheduler_mode = os.environ.get("CPERF_SCHEDULER_MODE") == "1"
        for s, batch in enumerate(batches):
            poller.response = {"items": batch}
            ctx = load_stream_context(db_session, seed["stream_id"])
            if scheduler_mode:
                db_session.rollback()
            t0 = time.perf_counter()
            if profile:
                profile.enable()
            result = runner.run(ctx, db=None if scheduler_mode else db_session)
            if profile:
                profile.disable()
            latencies.append((time.perf_counter()-t0)*1000)
            assert result["outcome"] in ("completed", "success"), result
        elapsed = time.perf_counter()-wall_before
        cpu = time.process_time()-cpu_before
        assert len(receipts) == BATCHES*route_count
        seen = set()
        hashes = []
        for route, payload in receipts:
            assert len(payload) == EVENTS
            s = int(payload[0]["event_id"][1:3])
            assert (s, route) not in seen
            seen.add((s, route))
            for actual, want in zip(payload, expected_batches[s, route]):
                assert actual.keys() == want.keys(), (actual.keys() - want.keys(), want.keys() - actual.keys())
                assert actual == want, [key for key in want if actual[key] != want[key]]
            hashes.append((s, route, digest(payload)))
        assert seen == set(expected_batches)
        assert batches == [[fixture_event(s, j) for j in range(EVENTS)] for s in range(BATCHES)]
        checkpoint = db_session.query(Checkpoint).filter_by(stream_id=seed["stream_id"]).one()
        assert checkpoint.checkpoint_value_json["last_success_event"]["event_id"] == "b04-e15"
        assert db_session.query(DeliveryLog).filter_by(
            stream_id=seed["stream_id"], stage="route_send_success").count() == BATCHES*route_count
        out = {"routes":route_count, "scheduler_mode":scheduler_mode, "input_eps": BATCHES*EVENTS/elapsed,
               "cpu_s":cpu, "wall_s":elapsed, "latencies_ms":latencies,
               "p50_ms":statistics.median(latencies), "rss_kb":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
               "receiver_events":BATCHES*EVENTS*route_count, "receipt_sha256":digest(sorted(hashes)),
               "checkpoint":"b04-e15", "errors":0}
        out["http_keepalive"] = keepalive
        out["http_connections"] = len(connections)
        if http_metrics:
            out["http_metrics"] = http_metrics
        if attached:
            out["sql_metrics"] = db_metrics
            out["db_stage_metrics"] = stage_metrics
        if profile:
            stats = pstats.Stats(profile).stats
            out["profile"] = [{"file": k[0].rsplit("/",1)[-1], "name":k[2], "calls":v[0], "self_s":v[2], "cum_s":v[3]}
                              for k,v in sorted(stats.items(),key=lambda x:x[1][3],reverse=True)[:35]]
            out["native_calls"] = {k[2]:v[0] for k,v in stats.items() if "control_copy_poc.try_" in k[2]}
        print("CPERF_HEAVY_JSON="+json.dumps(out,sort_keys=True))
    finally:
        for engine in attached:
            sa_event.remove(engine, "before_cursor_execute", before_sql)
            sa_event.remove(engine, "after_cursor_execute", after_sql)
        for url in urls:
            invalidate_httpx_client(f"webhook:{url}")
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
