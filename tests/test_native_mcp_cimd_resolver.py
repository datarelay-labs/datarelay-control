"""CIMD resolver contract using fake DNS and HTTP, no external network."""
import asyncio
import json
import socket

import httpx
import pytest

from app.native_mcp.cimd_resolver import fetch_cimd, _public_address

URL = "https://client.example/oauth.json"
BODY = json.dumps({"client_id": URL, "client_name": "Example",
                   "redirect_uris": ["https://client.example/cb"]}).encode()


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.1", "169.254.169.254", "100.64.0.1",
    "192.0.0.9", "192.88.99.1", "224.0.0.1", "240.0.0.1",
    "::1", "::ffff:8.8.8.8", "64:ff9b::808:808", "2002:0808:0808::",
    "fc00::1", "fe80::1", "ff02::1", "2001:db8::1", "3fff::1",
    "2606:4700::1111%eth0",
])
def test_special_use_rejected(address):
    with pytest.raises(ValueError):
        _public_address(address)


def run(monkeypatch, *, url=URL, authenticated=True, addresses=("8.8.8.8",),
        status=200, headers=None, body=BODY):
    calls = []
    real_client = httpx.AsyncClient

    async def dns(self, host, port, **kwargs):
        calls.append(("dns", host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                 "", (addr, port)) for addr in addresses]

    async def handle(request):
        calls.append(("http", str(request.url), request.headers["host"],
                      request.extensions["sni_hostname"]))
        return httpx.Response(status, headers=headers or {"Content-Type": "application/json"},
                              stream=httpx.ByteStream(body))

    def client(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", dns)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    try:
        return asyncio.run(fetch_cimd(url, authenticated=authenticated)), calls
    except ValueError:
        return None, calls


def test_pinned_address_and_original_host(monkeypatch):
    result, calls = run(monkeypatch)
    assert result.client.client_id == URL
    assert calls == [("dns", "client.example", 443),
                     ("http", "https://8.8.8.8/oauth.json", "client.example", "client.example")]


@pytest.mark.parametrize("url, authenticated", [
    (URL, False), ("http://client.example/oauth.json", True),
    ("https://client.example:8443/oauth.json", True),
    ("https://127.0.0.1/oauth.json", True),
])
def test_reject_before_dns(monkeypatch, url, authenticated):
    assert run(monkeypatch, url=url, authenticated=authenticated) == (None, [])


def test_mixed_dns_rejected_before_http(monkeypatch):
    result, calls = run(monkeypatch, addresses=("8.8.8.8", "127.0.0.1"))
    assert result is None and len(calls) == 1


@pytest.mark.parametrize("status,headers,body", [
    (302, {"Location": "https://other.example/meta"}, BODY),
    (404, None, BODY),
    (200, {"Content-Type": "text/html"}, BODY),
    (200, {"Content-Type": "application/json", "Content-Encoding": "gzip"}, BODY),
    (200, {"Content-Type": "application/json", "Content-Length": "16385"}, BODY),
    (200, None, b"x" * 16385),
    (200, None, BODY.replace(b"client.example", b"other.example")),
])
def test_bad_response_no_retry(monkeypatch, status, headers, body):
    result, calls = run(monkeypatch, status=status, headers=headers, body=body)
    assert result is None and len(calls) == 2
