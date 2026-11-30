"""Actual bounded PostgreSQL replay through the API and HTTP destination."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app.checkpoints.models import Checkpoint
from app.delivery.connection_pool import invalidate_httpx_client
from app.destinations.models import Destination
from app.logs.models import DeliveryLog
from app.mappings.models import Mapping
from app.sources.models import Source
from app.streams.models import Stream
from tests.test_backfill_replay import client, _reset_coordinator  # noqa: F401
from tests.test_database_query_replay_window import pg_events  # noqa: F401
from tests.test_stream_runner_e2e import _seed_stream_runtime


def test_pg_historical_replay_delivers_only_selected_rows(client, db_session, pg_events):
    source_config, table = pg_events
    seed = _seed_stream_runtime(db_session, failure_policies=["LOG_AND_CONTINUE"] * 2)
    sid = seed["stream_id"]
    stream = db_session.get(Stream, sid)
    source = db_session.get(Source, stream.source_id)
    source.source_type = "DATABASE_QUERY"
    source.config_json = source_config
    source.auth_json = {}
    stream.stream_type = "DATABASE_QUERY"
    stream.config_json = {
        "query": f"SELECT id, label AS message, created_at FROM {table}",
        "checkpoint_mode": "SINGLE_COLUMN",
        "checkpoint_column": "id",
        "max_rows_per_run": 100,
        "event_array_path": "$",
    }
    mapping = db_session.query(Mapping).filter_by(stream_id=sid).one()
    mapping.event_array_path = "$"
    mapping.field_mappings_json = {"event_id": "$.id", "message": "$.message"}
    checkpoint = db_session.query(Checkpoint).filter_by(stream_id=sid).one()
    checkpoint.checkpoint_value_json = {"last_success_event": {"event_id": 999, "gdc_db_watermark": 999}}
    before = dict(checkpoint.checkpoint_value_json)
    received = {0: [], 1: []}

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            route = int(self.path.rsplit("/", 1)[-1])
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received[route].extend(payload)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    urls = []
    try:
        for idx, did in enumerate(seed["destination_ids"]):
            url = f"http://127.0.0.1:{server.server_port}/ingest/{idx}"
            urls.append(url)
            db_session.get(Destination, did).config_json = {
                "url": url, "payload_mode": "BATCH_JSON_ARRAY", "batch_size": 100,
                "timeout_seconds": 3, "retry_count": 0,
            }
        db_session.commit()
        response = client.post("/api/v1/backfill/replay", json={
            "stream_id": sid,
            "start_time": "2026-11-01T00:00:00Z",
            "end_time": "2026-11-03T00:00:00Z",
            "dry_run": False,
        })
        assert response.status_code == 201, response.text
        job = response.json()
        assert job["status"] == "COMPLETED", job.get("error_summary")
        for route in (0, 1):
            assert [(str(event["event_id"]), event["message"]) for event in received[route]] == [
                ("2", "in-a"), ("3", "in-b"),
            ]
        assert job["delivery_summary_json"]["sent"] == 2
        db_session.expire_all()
        assert db_session.query(Checkpoint).filter_by(stream_id=sid).one().checkpoint_value_json == before
        assert db_session.query(DeliveryLog).filter_by(stream_id=sid).count() == 0
    finally:
        for url in urls:
            invalidate_httpx_client(f"webhook:{url}")
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
