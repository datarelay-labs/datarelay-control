"""Real HTTPX/httpcore TLS with a test-owned loopback server.

DNS and TCP routing are fixture-controlled; no external connections are made.
The TLS handshake, certificate verification, SNI and HTTP exchange are real.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import socket
import ssl

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from httpcore._backends.anyio import AnyIOBackend

from app.native_mcp.cimd_resolver import fetch_cimd

HOST = "client.example"
URL = f"https://{HOST}/oauth.json"
BODY = json.dumps({"client_id": URL, "client_name": "TLS fixture",
                   "redirect_uris": [f"https://{HOST}/cb"]}).encode()


def certificate(tmp_path, hostname):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
            .sign(key, hashes.SHA256()))
    certfile, keyfile = tmp_path / "cert.pem", tmp_path / "key.pem"
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                         serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
    return certfile, keyfile


@pytest.mark.parametrize("hostname, trust, accepted", [
    (HOST, True, True),
    ("different.example", True, False),
    (HOST, False, False),
])
def test_real_tls_identity(monkeypatch, tmp_path, hostname, trust, accepted):
    certfile, keyfile = certificate(tmp_path, hostname)
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(certfile, keyfile)
    client_context = ssl.create_default_context(cafile=str(certfile) if trust else None)
    assert client_context.check_hostname
    assert client_context.verify_mode == ssl.CERT_REQUIRED
    sni, requests, routes = [], [], []
    server_context.set_servername_callback(lambda _sock, name, _ctx: sni.append(name))
    actual_client = httpx.AsyncClient
    actual_connect = AnyIOBackend.connect_tcp

    async def scenario():
        async def respond(reader, writer):
            try:
                request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
                requests.append(request)
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                             + f"Content-Length: {len(BODY)}\r\nConnection: close\r\n\r\n".encode()
                             + BODY)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(respond, "127.0.0.1", 0, ssl=server_context)
        port = server.sockets[0].getsockname()[1]
        loop = asyncio.get_running_loop()

        async def fixture_dns(host, requested_port, **kwargs):
            assert (host, requested_port) == (HOST, 443)
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                     "", ("8.8.8.8", 443))]

        async def fixture_route(self, host, requested_port, **kwargs):
            # Assert production selected a numeric address, then route only
            # the test connection to this owned local TLS listener.
            routes.append((host, requested_port))
            assert (host, requested_port) == ("8.8.8.8", 443)
            return await actual_connect(self, "127.0.0.1", port, **kwargs)

        def fixture_client(**kwargs):
            assert kwargs["trust_env"] is False
            return actual_client(verify=client_context, **kwargs)

        monkeypatch.setattr(loop, "getaddrinfo", fixture_dns)
        monkeypatch.setattr(AnyIOBackend, "connect_tcp", fixture_route)
        monkeypatch.setattr(httpx, "AsyncClient", fixture_client)
        async with server:
            if accepted:
                result = await fetch_cimd(URL, authenticated=True)
                assert result.client.client_id == URL
            else:
                with pytest.raises(ValueError, match="metadata retrieval failed"):
                    await fetch_cimd(URL, authenticated=True)
        assert routes == [("8.8.8.8", 443)]
        assert sni == [HOST]
        if accepted:
            assert len(requests) == 1
            assert requests[0].startswith(b"GET /oauth.json HTTP/1.1\r\n")
            assert b"host: client.example\r\n" in requests[0].lower()
        else:
            assert not requests

    asyncio.run(scenario())
