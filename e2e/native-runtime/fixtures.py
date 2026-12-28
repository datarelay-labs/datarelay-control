"""Local fixtures for the Native Runtime E2E (stdlib only, loopback only).

* mock HTTP source:  GET /api/events?after_seq=N  -> next page of dataset events
* webhook receiver:  POST /hook/<name>             -> records raw body + headers
* syslog TCP / UDP / TLS listeners                 -> record raw bytes

Every received unit is appended to ``<out>/<kind>.jsonl`` as one JSON line with
the raw bytes base64-encoded, so verification works on exact wire bytes.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import socket
import socketserver
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dataset  # noqa: E402

_LOCK = threading.Lock()
_CONN_SEQ = [0]


def _record(out: Path, kind: str, payload: dict) -> None:
    payload = {"t": time.time(), **payload}
    line = json.dumps(payload, ensure_ascii=True) + "\n"
    with _LOCK:
        with (out / f"{kind}.jsonl").open("a", encoding="ascii") as fh:
            fh.write(line)


def _next_conn() -> int:
    with _LOCK:
        _CONN_SEQ[0] += 1
        return _CONN_SEQ[0]


def make_source_handler(out: Path):
    class SourceHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:  # noqa: D401
            return

        def do_GET(self) -> None:  # noqa: N802
            parts = urlsplit(self.path)
            if parts.path != "/api/events":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            query = parse_qs(parts.query, keep_blank_values=True)
            raw_after = (query.get("after_seq") or ["0"])[0]
            try:
                after = int(raw_after or "0")
            except ValueError:
                after = -1
            body = dataset.page_body(max(after, 0)) if after >= 0 else b'{"error":"bad after_seq"}'
            status = 200 if after >= 0 else 400
            items = json.loads(body).get("data", {}).get("items", []) if status == 200 else []
            _record(
                out,
                "source_requests",
                {
                    "path": self.path,
                    "after_seq": raw_after,
                    "status": status,
                    "served_seqs": [i["seq"] for i in items],
                    "authorization": self.headers.get("Authorization"),
                },
            )
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return SourceHandler


def make_webhook_handler(out: Path):
    class WebhookHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            _record(
                out,
                "webhook",
                {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "b64": base64.b64encode(body).decode("ascii"),
                },
            )
            resp = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    return WebhookHandler


def make_stream_handler(out: Path, kind: str):
    class StreamHandler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            conn = _next_conn()
            self.request.settimeout(None)
            while True:
                try:
                    chunk = self.request.recv(65536)
                except (OSError, ssl.SSLError):
                    break
                if not chunk:
                    break
                _record(out, kind, {"conn": conn, "b64": base64.b64encode(chunk).decode("ascii")})

    return StreamHandler


class _TCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class _TLSServer(_TCPServer):
    def __init__(self, addr, handler, ctx: ssl.SSLContext):
        super().__init__(addr, handler)
        self._ctx = ctx

    def get_request(self):
        sock, addr = super().get_request()
        return self._ctx.wrap_socket(sock, server_side=True), addr


def _udp_loop(out: Path, port: int) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    sock.bind(("127.0.0.1", port))
    while True:
        data, _addr = sock.recvfrom(65535)
        _record(out, "syslog_udp", {"b64": base64.b64encode(data).decode("ascii")})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--source-port", type=int, required=True)
    ap.add_argument("--webhook-port", type=int, required=True)
    ap.add_argument("--tcp-port", type=int, required=True)
    ap.add_argument("--udp-port", type=int, required=True)
    ap.add_argument("--tls-port", type=int, required=True)
    ap.add_argument("--tls-cert", required=True)
    ap.add_argument("--tls-key", required=True)
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    servers: list = []
    src = ThreadingHTTPServer(("127.0.0.1", args.source_port), make_source_handler(out))
    hook = ThreadingHTTPServer(("127.0.0.1", args.webhook_port), make_webhook_handler(out))
    tcp = _TCPServer(("127.0.0.1", args.tcp_port), make_stream_handler(out, "syslog_tcp"))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(args.tls_cert, args.tls_key)
    tls = _TLSServer(("127.0.0.1", args.tls_port), make_stream_handler(out, "syslog_tls"), ctx)
    servers.extend([src, hook, tcp, tls])
    for srv in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=_udp_loop, args=(out, args.udp_port), daemon=True).start()

    (out / "fixtures.ready").write_text(str(os.getpid()), encoding="ascii")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    stop.wait()
    for srv in servers:
        srv.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
