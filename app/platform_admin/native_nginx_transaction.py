"""Native nginx apply transaction core.

The host adapter is deliberately separate: it must hold the lifecycle lock,
verify the trusted configuration and listener ownership, perform durable
backup/journaling, and confine all privileged filesystem and subprocess
operations. This module never invokes a shell or writes host configuration.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, TypeVar

from app.platform_admin.native_nginx_apply import ApplyRequest, ApplyResult, decode_request
from app.platform_admin.nginx_runtime import render_native_nginx_site_conf


@dataclass(frozen=True)
class NativeRenderContext:
    api_port: int
    postgres_port: int
    server_name: str
    cert_path: str
    key_path: str
    ipv6_enabled: bool


@dataclass(frozen=True)
class ConfigCheck:
    ok: bool
    # Only an independently verified certificate-specific failure permits
    # HTTP fallback. A general nginx syntax/listener failure does not.
    certificate_failure: bool = False
    detail: str = ""


Snapshot = TypeVar("Snapshot")


class ApplyHost(Protocol[Snapshot]):
    def preflight(self, request: ApplyRequest, context: NativeRenderContext) -> None: ...
    def backup(self) -> Snapshot: ...
    def install_config(self, body: str) -> None: ...
    def test_config(self) -> ConfigCheck: ...
    def persist_ports(self, http_port: int, https_port: int) -> None: ...
    def reload(self) -> bool: ...
    def restore(self, snapshot: Snapshot) -> None: ...


class RecoveryRequired(RuntimeError):
    """Restoration could not be verified; the worker must stop processing."""


class ApplyRejected(RuntimeError):
    pass


def apply_transaction(request: ApplyRequest, context: NativeRenderContext,
                      host: ApplyHost[Snapshot]) -> ApplyResult:
    """Apply one request; restore both configuration and env on failure.

    A successful return requires successful nginx validation, port persistence,
    and reload. A rollback failure raises RecoveryRequired rather than
    reporting a misleading normal failure. The real host adapter must also
    recover a durable in-flight journal across process termination.
    """
    request = decode_request(request.encode(), api_port=context.api_port,
                             postgres_port=context.postgres_port)

    def render(tls: bool) -> str:
        return render_native_nginx_site_conf(
            tls_enabled=tls, redirect_http_to_https=tls and request.redirect_http_to_https,
            http_port=request.http_port, https_port=request.https_port,
            api_port=context.api_port, postgres_port=context.postgres_port,
            server_name=context.server_name, cert_path=context.cert_path,
            key_path=context.key_path, ipv6_enabled=context.ipv6_enabled)

    tls = request.tls_enabled
    primary = render(tls)
    try:
        host.preflight(request, context)
        snapshot = host.backup()
    except Exception:
        return ApplyResult("failed", False, "Preflight or backup failed; no configuration applied.")

    try:
        host.install_config(primary)
        check = host.test_config()
        fallback = False
        if not check.ok and tls and check.certificate_failure:
            tls = False
            fallback = True
            host.install_config(render(False))
            check = host.test_config()
        if not check.ok:
            raise ApplyRejected("nginx configuration validation failed")
        host.persist_ports(request.http_port, request.https_port)
        if not host.reload():
            raise ApplyRejected("nginx reload failed")
        message = "Applied HTTP-only fallback after certificate validation failure." if fallback else "Applied nginx configuration."
        return ApplyResult("applied", tls, message, check.detail)
    except Exception:
        try:
            host.restore(snapshot)
            if not host.test_config().ok or not host.reload():
                raise RecoveryRequired("restored configuration did not validate or reload")
        except Exception as recovery:
            raise RecoveryRequired("nginx rollback could not be verified; stop apply processing") from recovery
        # Never forward arbitrary exception text; it can contain secret values.
        return ApplyResult("failed", False, "Configuration apply failed; previous configuration restored.")
