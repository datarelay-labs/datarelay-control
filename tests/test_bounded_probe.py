"""Actual loopback transport qualification, without external egress."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
import time

import pytest

from app.http.bounded_probe import ApprovedProbeRoute, BoundedProbeClient, ProbeRejected
from app.connectors.auth_execute import run_stream_api_authenticated_request


@pytest.fixture
def local_http():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Host"),
                             self.headers.get("Authorization"), self.headers.get("Accept-Encoding")))
            try:
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/ok")
                    self.end_headers()
                elif self.path == "/compressed":
                    self.send_response(200)
                    self.send_header("Content-Encoding", "gzip")
                    self.end_headers()
                elif self.path == "/declared":
                    self.send_response(200)
                    self.send_header("Content-Length", "100000")
                    self.end_headers()
                elif self.path == "/oversize":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"x" * 8193)
                elif self.path == "/slow":
                    self.send_response(200)
                    self.end_headers()
                    for _ in range(20):
                        self.wfile.write(b"x")
                        self.wfile.flush()
                        time.sleep(.06)
                else:
                    data = b'{"events":[{"id":"fixture"}]}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", requests
        finally:
            server.shutdown()
            worker.join(timeout=2)
            assert not worker.is_alive()


def test_real_auth_execution_with_bounded_transport(local_http, monkeypatch):
    base, requests = local_http
    # Deliberately unusable ambient proxy must not affect the qualified route.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    result = run_stream_api_authenticated_request(
        api_origin="", connector_base_url=base, verify_ssl=True, proxy=None,
        timeout=30, auth_type="bearer", auth_config={"bearer_token": "fixture-only"},
        target_method="GET", target_url=base+"/ok", target_headers={},
        target_params={}, target_body=None,
        approved_probe_route=ApprovedProbeRoute(base+"/ok", "127.0.0.1"))
    assert result.success and result.parsed_json_preview == {"events":[{"id":"fixture"}]}
    assert requests == [("/ok", base.removeprefix("http://"), "Bearer fixture-only", "identity")]


@pytest.mark.parametrize("path", ["/redirect", "/compressed", "/declared", "/oversize"])
def test_reject_response_before_unbounded_buffering(local_http, path):
    base, requests = local_http
    client = BoundedProbeClient(ApprovedProbeRoute(base+path, "127.0.0.1", max_response_bytes=4096))
    with pytest.raises(ProbeRejected):
        client.request("GET", base+path)
    assert len(requests) == 1
    assert requests[0][0] == path


def test_wall_clock_deadline_even_with_trickle(local_http):
    base, requests = local_http
    client = BoundedProbeClient(ApprovedProbeRoute(base+"/slow", "127.0.0.1", timeout_seconds=.25))
    start = time.monotonic()
    with pytest.raises(ProbeRejected):
        client.request("GET", base+"/slow")
    assert time.monotonic() - start < 1.0
    assert len(requests) == 1


@pytest.mark.parametrize("change", [
    {"method":"POST"}, {"url":"different"}, {"params":{"x":"a"}},
    {"headers":{"Host":"elsewhere.invalid"}}, {"headers":{"Accept-Encoding":"gzip"}},
    {"follow_redirects":True}, {"json":{}},
])
def test_reject_request_overrides_without_io(local_http, change):
    base, requests = local_http
    client = BoundedProbeClient(ApprovedProbeRoute(base+"/ok", "127.0.0.1"))
    with pytest.raises(ProbeRejected):
        client.request(**({"method":"GET","url":base+"/ok"} | change))
    assert not requests


def test_one_shot_transport(local_http):
    base, requests = local_http
    client = BoundedProbeClient(ApprovedProbeRoute(base+"/ok", "127.0.0.1"))
    assert client.request("GET", base+"/ok").status_code == 200
    with pytest.raises(ProbeRejected):
        client.request("GET", base+"/ok")
    assert len(requests) == 1


@pytest.mark.parametrize("url,addr", [
    ("http://example.invalid/events","127.0.0.1"),
    ("https://example.invalid/events","169.254.169.254"),
    ("https://127.0.0.1/events","127.0.0.2"),
    ("https://example.invalid/events?secret=x","127.0.0.1"),
    ("https://user:pw@example.invalid/events","127.0.0.1"),
])
def test_route_rejects_ambiguous_or_unsupported_targets(url,addr):
    with pytest.raises(ProbeRejected):
        ApprovedProbeRoute(url,addr)


@pytest.mark.parametrize("change", [
    {"auth_type":"session_login"}, {"auth_type":"oauth2_client_credentials"},
    {"verify_ssl":False}, {"proxy":"http://fixture.invalid"},
    {"auth_type":"api_key", "auth_config":{"api_key_location":"query"}},
])
def test_reject_unsupported_auth_execution_without_io(local_http, change):
    base, requests = local_http
    args = dict(api_origin="",connector_base_url=base,verify_ssl=True,proxy=None,
        timeout=30,auth_type="no_auth",auth_config={},target_method="GET",
        target_url=base+"/ok",target_headers={},target_params={},target_body=None,
        approved_probe_route=ApprovedProbeRoute(base+"/ok","127.0.0.1"))
    with pytest.raises(ProbeRejected):
        run_stream_api_authenticated_request(**(args | change))
    assert not requests


@pytest.mark.parametrize("hostname,trust,accepted", [
    ("fixture.example", True, True), ("other.example", True, False),
    ("fixture.example", False, False),
])
def test_real_tls_original_hostname_and_pinned_ip(tmp_path, monkeypatch, hostname, trust, accepted):
    import ssl
    import httpx
    from tests.test_native_mcp_cimd_tls import certificate

    certfile, keyfile = certificate(tmp_path, hostname)
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(certfile, keyfile)
    client_context = ssl.create_default_context(cafile=str(certfile) if trust else None)
    sni, requests = [], []
    server_context.set_servername_callback(lambda _socket, name, _ctx: sni.append(name))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.headers.get("Host"))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    actual_client = httpx.AsyncClient

    def fixture_client(**kwargs):
        assert kwargs.pop("verify") is True
        assert kwargs["trust_env"] is False
        return actual_client(verify=client_context, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", fixture_client)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = server_context.wrap_socket(server.socket, server_side=True)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        worker.start()
        try:
            url = f"https://fixture.example:{server.server_port}/events"
            probe = BoundedProbeClient(ApprovedProbeRoute(url, "127.0.0.1"))
            if accepted:
                assert probe.request("GET", url).json() == {}
                assert requests == [f"fixture.example:{server.server_port}"]
            else:
                with pytest.raises(ProbeRejected):
                    probe.request("GET", url)
                assert not requests
            assert sni == ["fixture.example"]
        finally:
            server.shutdown()
            worker.join(timeout=2)
            assert not worker.is_alive()


@pytest.mark.parametrize("body", [
    b'{"id":1,"id":2}', b'{"n":NaN}', b'{"n":Infinity}', b'[] trailing',
    b'["a",' + b'0,' * 4100 + b'0]',
    b'[' * 20 + b'{}' + b']' * 20,
    b'"primitive"', b'{"bad":"\xff"}',
])
def test_shared_json_structure_rejects_before_product_analysis(body):
    from app.http.discovery_sample_limits import parse_bounded_json, SampleStructureRejected
    with pytest.raises(SampleStructureRejected):
        parse_bounded_json(body)


def test_duplicate_case_headers_are_rejected_before_io(local_http):
    base, requests = local_http
    client = BoundedProbeClient(ApprovedProbeRoute(base+"/ok", "127.0.0.1"))
    with pytest.raises(ProbeRejected):
        client.request("GET", base+"/ok", headers={"Authorization":"a", "authorization":"b"})
    assert not requests

def test_numeric_query_exact_and_single_use(local_http):
    base,requests=local_http
    route=ApprovedProbeRoute(base+"/ok","127.0.0.1")
    for params in ({"after":"6"},{"after":"7","extra":"1"},None):
        with pytest.raises(ProbeRejected):
            BoundedProbeClient(route,approved_numeric_query=("after",7)).request("GET",route.url,params=params)
    assert not requests
    client=BoundedProbeClient(route,approved_numeric_query=("after",7))
    assert client.request("GET",route.url,params={"after":"7"}).status_code==200
    with pytest.raises(ProbeRejected):
        client.request("GET",route.url,params={"after":"7"})
    assert [r[0] for r in requests]==["/ok?after=7"]

@pytest.mark.parametrize("kind,auth,expected",[
    ("basic",{"basic_username":"fixture-user","basic_password":"fixture-pass-123"},"Basic Zml4dHVyZS11c2VyOmZpeHR1cmUtcGFzcy0xMjM="),
    ("bearer",{"bearer_token":"fixture-token-123"},"Bearer fixture-token-123"),
    ("api_key",{"api_key_name":"Authorization","api_key_value":"fixture-key-123","api_key_location":"headers"},"fixture-key-123"),
])
def test_saved_credential_runtime_exact_header(local_http,kind,auth,expected):
    from app.pollers.http_poller import HttpPoller
    base,requests=local_http
    route=ApprovedProbeRoute(base+"/ok","127.0.0.1")
    cfg={"base_url":base,"auth_type":kind,**auth}
    assert HttpPoller(approved_probe_route=route).fetch(cfg,{"method":"GET","endpoint":"/ok"},None)
    assert requests==[("/ok",base.removeprefix("http://"),expected,"identity")]

def test_credential_echo_rejected_in_actual_response():
    import json
    secret="fixture-secret-echo-123"
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            raw=json.dumps({"items":[{"arbitrary":self.headers.get("Authorization")}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length",str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
    with ThreadingHTTPServer(("127.0.0.1",0),Handler) as server:
        worker=Thread(target=server.serve_forever,kwargs={"poll_interval":.02},daemon=True)
        worker.start()
        try:
            url=f"http://127.0.0.1:{server.server_port}/events"
            with pytest.raises(ProbeRejected) as exc:
                BoundedProbeClient(ApprovedProbeRoute(url,"127.0.0.1"),reject_credential_echo=True).request(
                    "GET",url,headers={"Authorization":"Bearer "+secret})
            assert secret not in str(exc.value)
        finally:
            server.shutdown()
            worker.join(timeout=2)

@pytest.mark.parametrize("override",[
    {"auth_type":"session_login"},
    {"auth_type":"api_key","api_key_name":"token","api_key_value":"fixture-only","api_key_location":"query_params"},
    {"auth_type":"bearer","bearer_token":"fixture-only","common_headers":{"Authorization":"override"}},
])
def test_runtime_saved_credential_rejects_unsupported_without_io(local_http,override):
    from app.pollers.http_poller import HttpPoller
    from app.runtime.errors import SourceFetchError
    base,requests=local_http
    with pytest.raises(SourceFetchError):
        HttpPoller(approved_probe_route=ApprovedProbeRoute(base+"/ok","127.0.0.1")).fetch(
            {"base_url":base,**override},{"method":"GET","endpoint":"/ok"},None)
    assert not requests
