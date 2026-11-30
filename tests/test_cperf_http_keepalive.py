"""Real loopback HTTP/1.1 reuse, retry and wire-contract regression."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from app.delivery.connection_pool import invalidate_httpx_client
from app.delivery.webhook_sender import WebhookSender
from app.runtime.errors import DestinationSendError


@pytest.mark.parametrize("mode", ["SINGLE_EVENT_OBJECT", "BATCH_JSON_ARRAY"])
def test_webhook_keepalive_retry_wire_contract(mode):
    requests = []
    connections = set()
    response_codes = iter([503, 200, 401])
    class Receiver(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def do_POST(self):
            connections.add(self.client_address)
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((body, self.headers.get("Content-Type"), self.headers.get("Idempotency-Key")))
            self.send_response(next(response_codes))
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/receive"
    config = {"url": url, "payload_mode": mode, "batch_size": 1,
              "retry_count": 2, "retry_backoff_seconds": 0, "timeout_seconds": 3}
    events = [{"n": 2**70, "text": "한글🛡", "nested": {"a": [None, {}, -0.0]}}, {"n": 2}]
    before = json.loads(json.dumps(events))
    try:
        with pytest.raises(DestinationSendError) as err:
            WebhookSender().send(events, config, idempotency_key="fixture-key")
        assert err.value.http_status == 401
        assert err.value.delivered_event_count == 1
        assert len(requests) == 3
        assert len(connections) == 1
        bodies = [e if mode == "SINGLE_EVENT_OBJECT" else [e] for e in events]
        # Exact current HTTPX JSON bytes and headers, not just decoded equivalence.
        expected = [httpx.Request("POST", url, json=b).content for b in bodies]
        assert requests == [(expected[0], "application/json", "fixture-key"),
                            (expected[0], "application/json", "fixture-key"),
                            (expected[1], "application/json", "fixture-key")]
        assert events == before
    finally:
        invalidate_httpx_client(f"webhook:{url}")
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
