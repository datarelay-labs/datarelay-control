"""Bounded sustained scheduler-style qualification; not a long-duration soak."""
from __future__ import annotations

import gc
import hashlib
import json
import os
import statistics
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from app.checkpoints.models import Checkpoint
from app.config import settings
from app.delivery.connection_pool import invalidate_httpx_client
from app.delivery.webhook_sender import WebhookSender
from app.destinations.models import Destination
from app.logs.models import DeliveryLog
from app.route_transform.models import RouteMapping, RouteEnrichment
from app.runners.stream_loader import load_stream_context
from tests.test_cperf_mapping_heavy_io import fixture_event, expected, mapping, digest
from tests.test_stream_runner_e2e import _FakePoller, _build_runner, _seed_stream_runtime


def _rss_kib():
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    raise AssertionError("VmRSS unavailable")


def test_sustained_scheduler_http_pg(db_session, monkeypatch):
    monkeypatch.setattr(settings, "GDC_ROUTE_PROCESSING_ENABLED", True)
    batches = int(os.environ.get("CPERF_SUSTAINED_BATCHES", "8"))
    assert 5 <= batches <= 60
    events = 16
    routes = 5
    # Slow destination introduces bounded backpressure, without changing order.
    slow_ms = int(os.environ.get("CPERF_SLOW_MS", "20"))
    assert 0 <= slow_ms <= 100
    hashes = hashlib.sha256()
    seen = set()
    failures = []
    connections = set()
    per_batch = []
    sample = []
    lock = threading.Lock()

    class Receiver(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def do_POST(self):
            try:
                route = int(self.path.rsplit("/", 1)[-1])
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                sequence = int(payload[0]["event_id"].split("-")[0][1:])
                assert len(payload) == events
                assert payload == [expected(sequence, j, route) for j in range(events)]
                with lock:
                    assert (sequence, route) not in seen
                    seen.add((sequence, route))
                    connections.add(self.client_address)
                    per_batch.append((sequence, route, digest(payload)))
                if route == 1:
                    time.sleep(slow_ms / 1000)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
            except Exception as exc:
                failures.append(type(exc).__name__ + ": " + str(exc)[:180])
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    urls = []
    try:
        seed = _seed_stream_runtime(db_session, failure_policies=["LOG_AND_CONTINUE"] * routes)
        for i, (rid, did) in enumerate(zip(seed["route_ids"], seed["destination_ids"])):
            db_session.add(RouteMapping(route_id=rid, field_mappings_json=mapping(i)))
            db_session.add(RouteEnrichment(route_id=rid, enrichment_json={"route_tag": f"route-{i}"}))
            dest = db_session.get(Destination, did)
            url = f"http://127.0.0.1:{server.server_port}/ingest/{i}"
            urls.append(url)
            dest.config_json = {"url": url, "payload_mode": "BATCH_JSON_ARRAY",
                                "batch_size": events, "timeout_seconds": 5, "retry_count": 0}
        db_session.commit()
        poller = _FakePoller()
        runner = _build_runner(poller=poller, webhook_sender=WebhookSender())
        start = time.perf_counter()
        cpu_start = time.process_time()
        initial_rss = _rss_kib()
        gc_start = [x["collections"] for x in gc.get_stats()]
        for s in range(batches):
            batch = [fixture_event(s, j) for j in range(events)]
            poller.response = {"items": batch}
            ctx = load_stream_context(db_session, seed["stream_id"])
            db_session.rollback()
            t0, c0 = time.perf_counter(), time.process_time()
            result = runner.run(ctx, db=None)
            elapsed, cpu = time.perf_counter() - t0, time.process_time() - c0
            assert result["outcome"] in ("completed", "success"), result
            assert not failures, failures
            assert len(per_batch) == routes
            assert {r for seq, r, _ in per_batch if seq == s} == set(range(routes))
            for entry in sorted(per_batch):
                hashes.update(json.dumps(entry, separators=(",", ":")).encode())
            per_batch.clear()
            assert batch == [fixture_event(s, j) for j in range(events)]
            sample.append({"batch": s, "wall_ms": elapsed * 1000, "cpu_ms": cpu * 1000,
                           "rss_kib": _rss_kib()})
        assert len(seen) == batches * routes
        row = db_session.query(Checkpoint).filter_by(stream_id=seed["stream_id"]).one()
        cursor = f"b{batches-1:02d}-e{events-1:02d}"
        assert row.checkpoint_value_json["last_success_event"]["event_id"] == cursor
        assert db_session.query(DeliveryLog).filter_by(
            stream_id=seed["stream_id"], stage="route_send_success").count() == batches * routes
        warm = sample[3:]
        lat = sorted(x["wall_ms"] for x in warm)
        import math
        pct = lambda q: lat[max(0, math.ceil(q * len(lat)) - 1)]
        elapsed = time.perf_counter() - start
        out = {"batches": batches, "routes": routes, "slow_ms": slow_ms,
               "input_events": batches * events, "receiver_events": batches * events * routes,
               "input_eps": batches * events / elapsed, "wall_s": elapsed,
               "cpu_s": time.process_time() - cpu_start,
               "rss_initial_kib": initial_rss, "rss_warm_kib": warm[0]["rss_kib"],
               "rss_final_kib": warm[-1]["rss_kib"], "rss_peak_sample_kib": max(x["rss_kib"] for x in sample),
               "warm_p50_ms": statistics.median(lat), "warm_p95_ms": pct(.95),
               "warm_p99_ms": pct(.99), "warm_max_cpu_ms": max(x["cpu_ms"] for x in warm),
               "gc_collections": [x["collections"] - y for x, y in zip(gc.get_stats(), gc_start)],
               "http_connections": len(connections), "checkpoint": cursor,
               "receipt_sha256": hashes.hexdigest(), "errors": len(failures), "samples": sample}
        print("CPERF_SUSTAINED_JSON=" + json.dumps(out, sort_keys=True))
    finally:
        for url in urls:
            invalidate_httpx_client(f"webhook:{url}")
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
