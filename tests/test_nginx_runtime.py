from __future__ import annotations

from pathlib import Path

import pytest

from app.platform_admin import nginx_runtime


def test_tls_ready_for_proxy_requires_both_files(tmp_path: Path) -> None:
    ok, detail = nginx_runtime.tls_ready_for_proxy(tmp_path / "missing.crt", tmp_path / "missing.key")
    assert ok is False
    assert "missing" in detail


def test_tls_ready_for_proxy_accepts_matching_pair(tmp_path: Path) -> None:
    from app.platform_admin.cert_service import generate_self_signed_certificate

    cert, key = tmp_path / "server.crt", tmp_path / "server.key"
    generate_self_signed_certificate(ip_sans=["127.0.0.1"], dns_sans=["control.example.invalid"],
                                     valid_days=1, cert_path=cert, key_path=key)
    ok, _ = nginx_runtime.tls_ready_for_proxy(cert, key)
    assert ok is True
    cert.write_bytes(b"not-a-pem")
    ok, _ = nginx_runtime.tls_ready_for_proxy(cert, key)
    assert ok is False


def _native(**overrides):
    values = dict(tls_enabled=True, redirect_http_to_https=True, http_port=28080,
                  https_port=28443, api_port=28000, postgres_port=25433,
                  server_name="control.example.invalid", cert_path="/var/lib/datarelay-control/tls/server.crt",
                  key_path="/var/lib/datarelay-control/tls/server.key", ipv6_enabled=False)
    return nginx_runtime.render_native_nginx_site_conf(**(values | overrides))


@pytest.mark.parametrize("tls,redirect,ipv6", [
    (False, False, False), (False, True, True), (True, False, False), (True, True, True),
])
def test_native_render(tls, redirect, ipv6):
    body = _native(tls_enabled=tls, redirect_http_to_https=redirect, ipv6_enabled=ipv6)
    assert "resolver " not in body and "default_server" not in body
    assert "map $http_upgrade $datarelay_control_connection_upgrade" in body
    assert "proxy_set_header Connection $datarelay_control_connection_upgrade;" in body
    assert "proxy_set_header Host $datarelay_control_request_authority;" in body
    assert "map $http_host $datarelay_control_request_authority" in body
    assert "proxy_set_header Host $host;" not in body
    assert "server_name control.example.invalid;" in body
    assert "listen 28080;" in body
    assert ("listen [::]:28080;" in body) == ipv6
    assert ("listen 28443 ssl;" in body) == tls
    assert ("ssl_session_cache shared:datarelay_control_ssl:10m;" in body) == tls
    assert ("return 308 https://$host:28443$request_uri;" in body) == (tls and redirect)
    assert "proxy_pass http://127.0.0.1:28000;" in body
    for path in ("/api/", "/health", "/assets/", "/"):
        assert f"location {path} {{" in body


@pytest.mark.parametrize("overrides", [
    {"http_port": True}, {"http_port": 0}, {"http_port": 8000},
    {"http_port": 28000}, {"https_port": 25433}, {"https_port": 28080},
    {"server_name": "bad; include /tmp/x;"}, {"server_name": "$host"},
    {"server_name": "bad..name"}, {"cert_path": "relative.crt"},
    {"key_path": "/tmp/../etc/key"}, {"key_path": "/tmp/x;include"},
    {"ipv6_enabled": "false"},
])
def test_native_renderer_rejects_invalid_values(overrides):
    with pytest.raises(ValueError):
        _native(**overrides)


def test_native_nginx_config_against_real_nginx(tmp_path):
    import shutil
    import subprocess
    executable = shutil.which("nginx")
    if executable is None:
        pytest.skip("native nginx executable not installed")
    from app.platform_admin.cert_service import generate_self_signed_certificate
    cert, key = tmp_path / "server.crt", tmp_path / "server.key"
    generate_self_signed_certificate(ip_sans=["127.0.0.1"], dns_sans=["control.example.invalid"],
                                     valid_days=1, cert_path=cert, key_path=key)
    key.chmod(0o600)
    dropin = tmp_path / "datarelay-control.conf"
    config = tmp_path / "nginx.conf"
    config.write_text(
        "error_log stderr;\n"
        f"pid {tmp_path}/nginx.pid;\n"
        "events { worker_connections 32; }\nhttp {\n"
        "access_log off;\n"
        + "".join(f"{name}_temp_path {tmp_path}/{name};\n" for name in
                  ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"))
        + "map $http_upgrade $connection_upgrade { default upgrade; '' close; }\n"
        + "server { listen 28080 default_server; server_name other.example.invalid; return 204; }\n"
        + f"include {dropin};\n}}\n"
    )
    for tls, redirect in ((False, False), (True, False), (True, True)):
        dropin.write_text(_native(tls_enabled=tls, redirect_http_to_https=redirect,
                                   cert_path=str(cert), key_path=str(key)))
        result = subprocess.run([executable, "-t", "-p", str(tmp_path) + "/", "-c", str(config)],
                                capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "conflicting server name" not in result.stderr


def test_native_tls_proxy_preserves_authority(tmp_path):
    """Real TLS and upstream authority; never touch the running nginx service."""
    import http.client
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import shutil
    import socket
    import ssl
    import subprocess
    import threading
    import time

    executable = shutil.which("nginx")
    if executable is None:
        pytest.skip("native nginx executable not installed")
    from app.platform_admin.cert_service import generate_self_signed_certificate

    class Echo(BaseHTTPRequestHandler):
        def do_GET(self):
            body = (self.headers["Host"] + "|" + self.headers["X-Forwarded-Proto"]
                    + "|" + self.path).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    def free_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    cert, key = tmp_path / "server.crt", tmp_path / "server.key"
    generate_self_signed_certificate(ip_sans=["127.0.0.1"], dns_sans=["localhost"],
                                     valid_days=1, cert_path=cert, key_path=key)
    upstream = HTTPServer(("127.0.0.1", 0), Echo)
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    process = None
    try:
        http_port, https_port = free_port(), free_port()
        assert http_port != https_port
        body = _native(http_port=http_port, https_port=https_port,
                       api_port=upstream.server_port, server_name="localhost",
                       cert_path=str(cert), key_path=str(key))
        # Confine this disposable instance to loopback, leaving all proxy
        # directives from the actual native renderer unchanged.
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
        for _ in range(100):
            assert process.poll() is None
            try:
                with socket.create_connection(("127.0.0.1", https_port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            pytest.fail("isolated nginx did not listen")
        context = ssl.create_default_context(cafile=str(cert))
        for path in ("/mcp", "/.well-known/oauth-authorization-server", "/api/v1/connectors/"):
            for authority in (f"localhost:{https_port}", "wrong.invalid:12345"):
                client = http.client.HTTPSConnection("localhost", https_port, context=context, timeout=3)
                try:
                    client.request("GET", path, headers={"Host": authority})
                    response = client.getresponse()
                    assert response.status == 200
                    assert response.read().decode() == f"{authority}|https|{path}"
                finally:
                    client.close()
        client = http.client.HTTPConnection("127.0.0.1", http_port, timeout=3)
        try:
            client.request("GET", "/mcp", headers={"Host": f"localhost:{http_port}"})
            response = client.getresponse()
            assert response.status == 308
            assert response.getheader("Location") == f"https://localhost:{https_port}/mcp"
        finally:
            client.close()
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=5)
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=5)
