"""Render nginx reverse-proxy config and trigger in-container reload (optional)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

import httpx

from app.config import settings
from app.platform_admin.cert_service import verify_tls_pem_pair


def _resolve_conf_path() -> Path:
    p = Path(settings.GDC_NGINX_CONF_PATH).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    return p


def _upstream_proxy_pass() -> str:
    host = settings.GDC_UPSTREAM_API_HOST.strip() or "127.0.0.1"
    port = int(settings.GDC_UPSTREAM_API_PORT or 8000)
    return f"http://{host}:{port}"


def _upstream_ui_proxy_pass() -> str:
    host = (settings.GDC_UPSTREAM_UI_HOST or "frontend").strip() or "frontend"
    port = int(settings.GDC_UPSTREAM_UI_PORT or 80)
    return f"http://{host}:{port}"


def _https_redirect_target(*, https_port: int | None = None) -> str:
    """Return the ``https://`` prefix + host variable fragment for ``return 301``."""

    effective_https_port = int(
        https_port if https_port is not None else (settings.GDC_PUBLIC_HTTPS_PORT or settings.GDC_HTTPS_PORT or 0)
    )
    if effective_https_port in (0, 443):
        return "https://$host"
    return f"https://$host:{effective_https_port}"


def _proxy_common_directives(connection_variable: str = "$connection_upgrade",
                             host_variable: str = "$host") -> str:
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
    api_upstream: str = "$gdc_api_upstream",
    ui_upstream: str = "$gdc_ui_upstream",
    connection_variable: str = "$connection_upgrade",
    host_variable: str = "$host",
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


def render_nginx_site_conf(
    *,
    tls_enabled: bool,
    redirect_http_to_https: bool,
    cert_container_path: str,
    key_container_path: str,
    https_port: int | None = None,
) -> str:
    """Return a full ``server { ... }`` style config file body (one or more server blocks)."""

    base = _upstream_proxy_pass()
    ui_base = _upstream_ui_proxy_pass()
    location = _location_blocks()

    blocks: list[str] = ["resolver 127.0.0.11 ipv6=off valid=10s;\n"]

    if tls_enabled and redirect_http_to_https:
        target = _https_redirect_target(https_port=https_port)
        blocks.append(
            "server {\n"
            "    listen 80 default_server;\n"
            "    listen [::]:80 default_server;\n"
            f"    return 301 {target}$request_uri;\n"
            "}\n"
        )
    else:
        blocks.append(
            "server {\n"
            "    listen 80 default_server;\n"
            "    listen [::]:80 default_server;\n"
            f"    set $gdc_api_upstream {base};\n"
            f"    set $gdc_ui_upstream {ui_base};\n"
            f"{location}"
            "}\n"
        )

    if tls_enabled:
        blocks.append(
            "server {\n"
            "    listen 443 ssl default_server;\n"
            "    listen [::]:443 ssl default_server;\n"
            f"    set $gdc_api_upstream {base};\n"
            f"    set $gdc_ui_upstream {ui_base};\n"
            f"    ssl_certificate {cert_container_path};\n"
            f"    ssl_certificate_key {key_container_path};\n"
            "    ssl_session_cache shared:SSL:10m;\n"
            "    ssl_session_timeout 10m;\n"
            f"{location}"
            "}\n"
        )

    return "".join(blocks)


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
        http_body = f"    return 308 {target}$request_uri;\n"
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


def write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


@dataclass(frozen=True)
class NginxApplyOutcome:
    wrote_config: bool
    used_https_block: bool
    effective_redirect: bool
    reload_ok: bool
    reload_detail: str
    fell_back_to_http: bool


def reload_proxy_via_http() -> tuple[bool, str]:
    url = (settings.GDC_PROXY_RELOAD_URL or "").strip()
    if not url:
        return False, "GDC_PROXY_RELOAD_URL is not set"
    token = (settings.GDC_PROXY_RELOAD_TOKEN or "").strip()
    if not token:
        return False, "GDC_PROXY_RELOAD_TOKEN is not set"
    try:
        with httpx.Client(timeout=10.0) as client:
            r = client.post(
                url,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"action": "reload"},
            )
    except Exception as exc:
        return False, f"reload request failed: {exc}"
    if r.status_code >= 400:
        return False, f"reload HTTP {r.status_code}: {r.text[:500]}"
    return True, (r.text or "ok")[:500]


def apply_nginx_runtime(
    *,
    desired_https: bool,
    desired_redirect: bool,
    cert_host_path: Path,
    key_host_path: Path,
    https_port: int | None = None,
) -> NginxApplyOutcome:
    """Write nginx config and reload. On reload failure after enabling TLS, fall back to HTTP-only."""

    conf_path = _resolve_conf_path()
    cert_in = (settings.GDC_NGINX_TLS_CERT_CONTAINER_PATH or "/var/gdc/tls/server.crt").strip()
    key_in = (settings.GDC_NGINX_TLS_KEY_CONTAINER_PATH or "/var/gdc/tls/server.key").strip()

    tls_ok, _tls_msg = (
        tls_ready_for_proxy(cert_host_path, key_host_path) if desired_https else (False, "")
    )
    use_tls = bool(desired_https and tls_ok)
    effective_redirect = bool(use_tls and desired_redirect)

    primary = render_nginx_site_conf(
        tls_enabled=use_tls,
        redirect_http_to_https=effective_redirect,
        cert_container_path=cert_in,
        key_container_path=key_in,
        https_port=https_port,
    )
    write_atomic(conf_path, primary)
    if not (settings.GDC_PROXY_RELOAD_URL or "").strip():
        return NginxApplyOutcome(
            wrote_config=True,
            used_https_block=use_tls,
            effective_redirect=effective_redirect,
            reload_ok=True,
            reload_detail="nginx config written; GDC_PROXY_RELOAD_URL not set (reload the proxy manually to apply)",
            fell_back_to_http=False,
        )

    ok, detail = reload_proxy_via_http()
    fell_back = False

    if not ok and use_tls:
        fallback = render_nginx_site_conf(
            tls_enabled=False,
            redirect_http_to_https=False,
            cert_container_path=cert_in,
            key_container_path=key_in,
            https_port=https_port,
        )
        write_atomic(conf_path, fallback)
        ok2, detail2 = reload_proxy_via_http()
        fell_back = True
        return NginxApplyOutcome(
            wrote_config=True,
            used_https_block=False,
            effective_redirect=False,
            reload_ok=ok2,
            reload_detail=f"tls reload failed ({detail}); fell back to HTTP-only: {detail2}",
            fell_back_to_http=True,
        )

    return NginxApplyOutcome(
        wrote_config=True,
        used_https_block=use_tls,
        effective_redirect=effective_redirect,
        reload_ok=ok,
        reload_detail=detail,
        fell_back_to_http=fell_back,
    )


def probe_proxy_health() -> tuple[bool, str]:
    url = (settings.GDC_PROXY_INTERNAL_HEALTH_URL or "").strip()
    if not url:
        return False, "not_configured"
    try:
        with httpx.Client(timeout=3.0) as client:
            r = client.get(url)
    except Exception as exc:
        return False, str(exc)
    if r.status_code >= 400:
        return False, f"HTTP {r.status_code}"
    return True, "ok"
