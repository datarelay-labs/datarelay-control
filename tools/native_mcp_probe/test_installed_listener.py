"""Actual loopback native listener against a disposable product catalog.

This verifies HTTP and the official SDK, not browser acceptance. The frontend
distribution is an explicitly supplied build artifact, never a live deployment.
"""
import asyncio
from contextlib import contextmanager, ExitStack
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import socket
import shutil
import ssl
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from tests.conftest import (
    _guard_destructive_db_ops, db_session, reset_db, db_engine, test_db_url, project_root,
)
from tools.native_mcp_probe.test_installed_read_host import install_values


class BuildAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = []

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if key in ("src", "href") and value and value.startswith("/assets/"):
                self.paths.append(value)


@contextmanager
def listener(app, sock):
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        yield
    finally:
        server.should_exit = True
        thread.join(15)
        assert not thread.is_alive()


@contextmanager
def native_tls_proxy(tmp_path, api_port):
    """Actual native renderer, isolated loopback nginx, verified TLS."""
    from app.platform_admin import nginx_runtime
    from app.platform_admin.cert_service import generate_self_signed_certificate

    render = getattr(nginx_runtime, "render_native_nginx_site_conf", None)
    if render is None:
        pytest.skip("native installer renderer must be reconciled into candidate")
    executable = shutil.which("nginx")
    if executable is None:
        pytest.skip("native nginx executable required")
    tmp_path.mkdir()
    cert, key = tmp_path / "server.crt", tmp_path / "server.key"
    generate_self_signed_certificate(ip_sans=["127.0.0.1"], dns_sans=["localhost"],
                                     valid_days=1, cert_path=cert, key_path=key)
    # Reserve distinct ephemeral ports until the configuration is written.
    with ExitStack() as reservations:
        ports = []
        for _ in range(3):
            sock = reservations.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
        http_port, https_port, postgres_port = ports
        body = render(tls_enabled=True, redirect_http_to_https=True,
                      http_port=http_port, https_port=https_port, api_port=api_port,
                      postgres_port=postgres_port, server_name="localhost",
                      cert_path=str(cert), key_path=str(key), ipv6_enabled=False)
        body = body.replace(f"listen {http_port};", f"listen 127.0.0.1:{http_port};")
        body = body.replace(f"listen {https_port} ssl;", f"listen 127.0.0.1:{https_port} ssl;")
        config = tmp_path / "nginx.conf"
        config.write_text(f"pid {tmp_path}/nginx.pid; error_log {tmp_path}/error.log; "
                          "events {} http { access_log off; " + "".join(
                              f"{name}_temp_path {tmp_path}/{name}; " for name in
                              ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"))
                          + body + "}")
    command = [executable, "-p", str(tmp_path) + "/", "-c", str(config)]
    subprocess.run(command + ["-t"], check=True, timeout=10)
    process = subprocess.Popen(command + ["-g", "daemon off;"])
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            assert process.poll() is None
            try:
                with socket.create_connection(("127.0.0.1", https_port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.fail("isolated nginx did not listen")
        yield f"https://localhost:{https_port}", ssl.create_default_context(cafile=str(cert))
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)


@pytest.mark.parametrize("tls", [False, True], ids=["http", "native-tls"])
def test_installed_native_listener(db_session, db_engine, test_db_url, tmp_path, monkeypatch, tls):
    from app import main as product_main
    from app.auth.security import get_password_hash
    from app.config import settings
    from app.native_mcp.admission import AdmissionPolicy
    from app.native_mcp.client_registry import ClientRegistry
    from app.native_mcp.grant_store import grant_metadata, pkce_s256
    from app.native_mcp.service import create_app
    from app.native_mcp.schema import provision_v1, require_grant_schema
    from app.platform_admin.models import PlatformUser

    _guard_destructive_db_ops(test_db_url)
    assert db_engine.url.database == "gdc_pytest"
    frontend_path = os.environ.get("CONTROL_MCP_E2E_FRONTEND_DIST")
    if not frontend_path:
        pytest.skip("explicit native frontend build artifact required")
    dist = Path(frontend_path).resolve(strict=True)
    assert (dist / "index.html").is_file()
    html = (dist / "mcp-consent.html").read_text()
    parser = BuildAssets()
    parser.feed(html)
    assert parser.paths and all((dist / p.lstrip("/")).is_file() for p in parser.paths)

    monkeypatch.setattr(product_main, "_FRONTEND_DIST", dist)
    monkeypatch.setattr(settings, "REQUIRE_AUTH", True)
    monkeypatch.setattr(settings, "AUTH_DEV_HEADER_TRUST", False)
    monkeypatch.setattr(settings, "GDC_ENABLE_IN_PROCESS_SCHEDULER", False)

    password = "Private-installed-listener-fixture-1!"
    username = "installed-listener-fixture"
    db_session.add(PlatformUser(username=username, password_hash=get_password_hash(password),
                                role="VIEWER", status="ACTIVE", token_version=1))
    db_session.commit()

    assert provision_v1(db_engine) is True
    assert provision_v1(db_engine) is False
    require_grant_schema(db_engine)
    from app.native_mcp.grant_fingerprint import fingerprint
    from sqlalchemy import text
    with db_engine.connect() as conn:
        catalog, role, oid = conn.execute(text(
            "SELECT current_database(), current_user, oid::bigint FROM pg_database WHERE datname=current_database()"
        )).one()
        revision = conn.execute(text("SELECT version_num FROM public.alembic_version")).scalar_one()

    def grant_digest():
        return fingerprint(db_engine, catalog=catalog, role=role, revision=revision, database_oid=oid)

    try:
        with ExitStack() as stack, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            if tls:
                issuer, verify = stack.enter_context(native_tls_proxy(tmp_path / "proxy", port))
            else:
                issuer, verify = f"http://127.0.0.1:{port}", True
            resource = issuer + "/mcp"
            redirect = "http://127.0.0.1:1/callback"
            verifier = "v" * 43
            values = install_values() | {"issuer": issuer, "access_lifetime": 300, "absolute_lifetime": 600}
            registry = ClientRegistry(db_engine, issuer=issuer, resource=resource,
                approve_metadata=lambda _: True, admission_policy=AdmissionPolicy(**values["admission"]))
            registered = registry.register_public(json.dumps({
                "client_name": "Installed listener fixture", "redirect_uris": [redirect],
            }).encode())
            assert provision_v1(db_engine) is False
            assert registry.lookup(registered.client_id) == registered
            config = tmp_path / "install.json"
            config.write_text(json.dumps(values))
            monkeypatch.setenv("CONTROL_MCP_INSTALL_CONFIG", str(config))
            app = create_app()
            with listener(app, sock), httpx.Client(base_url=issuer, timeout=10, trust_env=False, verify=verify) as http:
                assert http.get("/health").status_code == 200
                assert http.get("/").content == (dist / "index.html").read_bytes()
                assert http.get("/favicon.svg").content == (dist / "favicon.svg").read_bytes()
                assert http.get(settings.API_PREFIX + "/connectors/").status_code == 401
                meta = http.get("/.well-known/oauth-authorization-server")
                assert meta.status_code == 200 and meta.json()["issuer"] == issuer
                assert "registration_endpoint" not in meta.json()
                assert http.get("/register").status_code == 404
                assert http.get("/authorize", headers={"Host": "wrong.invalid"}).status_code == 421
                start = http.get("/authorize", params={
                    "client_id": registered.client_id, "redirect_uri": redirect,
                    "response_type": "code", "code_challenge": pkce_s256(verifier),
                    "code_challenge_method": "S256", "state": "fixture-state",
                    "scope": "control.read", "resource": resource,
                })
                assert start.status_code == 303
                ref = urlsplit(start.headers["location"]).fragment
                assert ref
                consent = http.get("/consent")
                assert consent.status_code == 200 and consent.text == html
                assert consent.headers["cache-control"] == "no-store"
                for path in parser.paths:
                    asset = http.get(path)
                    assert asset.status_code == 200, path
                    assert asset.content == (dist / path.lstrip("/")).read_bytes()
                logo = http.get("/logo/datarelay-logo.svg")
                assert logo.status_code == 200
                assert logo.content == (dist / "logo/datarelay-logo.svg").read_bytes()
                assert http.get("/assets/missing.js").status_code == 404
                assert http.get("/assets/../api/v1/connectors/").status_code == 401
                login = http.post(settings.API_PREFIX + "/auth/login", json={
                    "username": username, "password": password,
                })
                assert login.status_code == 200
                jwt = login.json()["access_token"]
                human_headers = {"Origin": issuer, "Authorization": "Bearer " + jwt}
                assert http.get(settings.API_PREFIX + "/connectors/",
                                headers={"Authorization": "Bearer " + jwt}).status_code == 200
                assert http.post("/consent/review", data={"reference": ref},
                                 headers=human_headers | {"Origin": "https://wrong.invalid"}).status_code == 403
                review = http.post("/consent/review", data={"reference": ref}, headers=human_headers)
                assert review.status_code == 200 and review.json()["scope"] == "control.read"
                done = http.post("/consent/complete", data={"reference": ref, "decision": "approve"},
                                 headers=human_headers)
                assert done.status_code == 200
                code = parse_qs(urlsplit(done.json()["redirect_uri"]).query)["code"][0]
                token = http.post("/token", data={
                    "grant_type": "authorization_code", "client_id": registered.client_id,
                    "resource": resource, "redirect_uri": redirect, "code": code, "code_verifier": verifier,
                })
                assert token.status_code == 200
                bearer = token.json()["access_token"]

                async def exercise():
                    async with httpx.AsyncClient(headers={"Authorization": "Bearer " + bearer},
                                                 timeout=10, trust_env=False, verify=verify) as transport:
                        async with streamable_http_client(resource, http_client=transport) as (read, write):
                            async with ClientSession(read, write) as session:
                                await session.initialize()
                                names = {tool.name for tool in (await session.list_tools()).tools}
                                assert "get_control_capabilities" in names
                                assert not names & {"create_http_connector", "deploy_reviewed_stream", "approve"}
                                result = await session.call_tool("get_control_capabilities", {})
                                assert not result.is_error and result.structured_content["role"] == "VIEWER"

                asyncio.run(exercise())
            admitted_digest = grant_digest()
            sock.close()
            # Disable the optional entry point, without deleting schema or grants.
            # These are real TCP listener lifecycles on the private test catalog;
            # no systemd service or existing deployment is changed.
            def bound_socket():
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("127.0.0.1", port))
                return sock

            request_headers = {"Authorization": "Bearer " + bearer,
                               "Accept": "application/json, text/event-stream"}
            payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
            with bound_socket() as sock, listener(product_main.app, sock), httpx.Client(
                    base_url=issuer, timeout=10, trust_env=False, verify=verify) as http:
                assert http.get("/health").status_code == 200
                assert http.get(settings.API_PREFIX + "/connectors/",
                                headers={"Authorization": "Bearer " + jwt}).status_code == 200
                assert http.post("/mcp", headers=request_headers, json=payload).status_code in (401, 403, 404, 405)
            require_grant_schema(db_engine)
            assert grant_digest() == admitted_digest
            # A fresh factory reopens the same existing grants, using the same
            # exact issuer and previously approved client. No new login or consent.
            with bound_socket() as sock, listener(create_app(), sock), httpx.Client(
                    base_url=issuer, timeout=10, trust_env=False, verify=verify) as http:
                asyncio.run(exercise())
                assert grant_digest() == admitted_digest
                assert http.post("/revoke", data={"token": bearer, "client_id": registered.client_id,
                                                  "resource": resource}).status_code == 200
                assert http.post("/mcp", headers=request_headers, json=payload).status_code == 401
            revoked_digest = grant_digest()
            assert revoked_digest != admitted_digest
            # Revocation remains effective after another listener restart.
            with bound_socket() as sock, listener(create_app(), sock), httpx.Client(
                    base_url=issuer, timeout=10, trust_env=False, verify=verify) as http:
                assert http.post("/mcp", headers=request_headers, json=payload).status_code == 401
                assert http.get("/health").status_code == 200
            assert grant_digest() == revoked_digest
    finally:
        grant_metadata.drop_all(db_engine)
