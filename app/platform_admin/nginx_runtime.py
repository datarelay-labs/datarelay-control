"""Render the native nginx drop-in for DataRelay Control.

The drop-in is applied only by the privileged native apply helper
(``native_nginx_apply`` request/result protocol); this module never writes
host configuration, reloads nginx or calls a network endpoint.
"""

from __future__ import annotations

from pathlib import Path
import re

from app.config import settings
from app.platform_admin.cert_service import verify_tls_pem_pair


def _resolve_conf_path() -> Path:
    p = Path(settings.GDC_NGINX_CONF_PATH).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    return p


def _https_redirect_target(*, https_port: int | None = None) -> str:
    """Return the ``https://`` prefix + host variable fragment for ``return 301``."""

    effective_https_port = int(
        https_port if https_port is not None else (settings.GDC_PUBLIC_HTTPS_PORT or settings.GDC_HTTPS_PORT or 0)
    )
    if effective_https_port in (0, 443):
        return "https://$host"
    return f"https://$host:{effective_https_port}"


def _proxy_common_directives(connection_variable: str, host_variable: str) -> str:
    return (
        "    proxy_http_version 1.1;\n"
        f"    proxy_set_header Host {host_variable};\n"
        "    proxy_set_header X-Real-IP $remote_addr;\n"
        "    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
        "    proxy_set_header X-Forwarded-Proto $scheme;\n"
        "    proxy_set_header Upgrade $http_upgrade;\n"
        f"    proxy_set_header Connection {connection_variable};\n"
        "    proxy_read_timeout 300s;\n"
        "    proxy_send_timeout 300s;\n"
    )


def _location_blocks(
    api_upstream: str,
    ui_upstream: str,
    connection_variable: str,
    host_variable: str,
) -> str:
    common = _proxy_common_directives(connection_variable, host_variable)
    return (
        "    location /api/ {\n"
        f"{common}"
        f"        proxy_pass {api_upstream};\n"
        "    }\n"
        "    location /health {\n"
        f"{common}"
        f"        proxy_pass {api_upstream};\n"
        "    }\n"
        "    location /assets/ {\n"
        f"{common}"
        f"        proxy_pass {ui_upstream};\n"
        "    }\n"
        "    location / {\n"
        f"{common}"
        f"        proxy_pass {ui_upstream};\n"
        "    }\n"
    )



def render_native_nginx_site_conf(
    *,
    tls_enabled: bool,
    redirect_http_to_https: bool,
    http_port: int,
    https_port: int,
    api_port: int,
    postgres_port: int,
    server_name: str,
    cert_path: str,
    key_path: str,
    ipv6_enabled: bool,
) -> str:
    """Pure native drop-in renderer, shared by installer and future apply helper.

    No host inspection, filesystem writes, reloads, or privilege changes.
    Callers must separately qualify port availability and TLS ownership.
    """
    from app.platform_admin.network_config import RESERVED_PLATFORM_PORTS

    ports = (http_port, https_port, api_port, postgres_port)
    if any(type(port) is not int or not 1 <= port <= 65535 for port in ports):
        raise ValueError("ports must be integers between 1 and 65535")
    if len(set(ports)) != len(ports):
        raise ValueError("native listener ports must be distinct")
    if {http_port, https_port} & RESERVED_PLATFORM_PORTS:
        raise ValueError("reserved platform listener port")
    # A single literal DNS name / IPv4 or the default underscore; no nginx
    # variables, wildcard directives, whitespace, regex or injected syntax.
    if server_name != "_" and (
        len(server_name) > 253 or not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in server_name.rstrip(".").split(".")
        ) or server_name.endswith("..")
    ):
        raise ValueError("invalid native server_name")
    for path in (cert_path, key_path):
        if not re.fullmatch(r"/[A-Za-z0-9_./-]+", path) or ".." in Path(path).parts:
            raise ValueError("invalid native TLS path")
    if any(type(flag) is not bool for flag in (tls_enabled, redirect_http_to_https, ipv6_enabled)):
        raise ValueError("native flags must be boolean")

    upstream = f"http://127.0.0.1:{api_port}"
    # Preserve the incoming authority (including a non-default port). MCP
    # validates it against its configured issuer; do not substitute a trusted host.
    location = _location_blocks(upstream, upstream, "$datarelay_control_connection_upgrade",
                                "$datarelay_control_request_authority")
    blocks = ["map $http_upgrade $datarelay_control_connection_upgrade { default upgrade; '' close; }\n",
              "map $http_host $datarelay_control_request_authority { default $http_host; '' $host; }\n"]

    def listeners(port: int, tls: bool = False) -> str:
        suffix = " ssl" if tls else ""
        result = f"    listen {port}{suffix};\n"
        if ipv6_enabled:
            result += f"    listen [::]:{port}{suffix};\n"
        return result + f"    server_name {server_name};\n"

    if tls_enabled and redirect_http_to_https:
        target = _https_redirect_target(https_port=https_port)
        # Temporary on purpose: a browser keeps a permanent redirect, so after HTTPS is switched
        # off it would never reach the HTTP listener again (BFS F-2202).
        http_body = f"    return 307 {target}$request_uri;\n"
    else:
        http_body = location
    blocks.append("server {\n" + listeners(http_port) + http_body + "}\n")
    if tls_enabled:
        blocks.append(
            "server {\n" + listeners(https_port, tls=True)
            + f"    ssl_certificate {cert_path};\n"
            + f"    ssl_certificate_key {key_path};\n"
            + "    ssl_session_cache shared:datarelay_control_ssl:10m;\n"
            + "    ssl_session_timeout 10m;\n"
            + location + "}\n"
        )
    return "".join(blocks)


def tls_ready_for_proxy(cert_host_path: Path, key_host_path: Path) -> tuple[bool, str]:
    if not cert_host_path.is_file() or not key_host_path.is_file():
        return False, "certificate or key file missing"
    return verify_tls_pem_pair(cert_host_path, key_host_path)
