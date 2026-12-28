"""HTTP routes for operator administration (HTTPS config, local users, password change)."""

from __future__ import annotations

import os
import platform
import sys
from typing import Any, Literal
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import Response
from starlette.status import HTTP_422_UNPROCESSABLE_CONTENT
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.security import get_password_hash, verify_password
from app.auth.login_throttle import (
    check_login_allowed, client_ip_from_request, record_login_failure,
)
from app.config import API_IMPLEMENTATION_VERSION, settings
from app.database import get_db, get_db_read_bounded
from app.platform_admin.cert_service import (
    backup_tls_pem_files,
    generate_self_signed_certificate,
    read_certificate_names_pem,
    read_certificate_not_after_pem,
    verify_tls_pem_pair,
)
from app.platform_admin.timezone_util import validate_iana_timezone
from app.platform_admin.cleanup_scheduler import get_cleanup_scheduler
from app.platform_admin.cleanup_service import CATEGORIES, run_cleanup
from app.platform_admin.alert_monitor import get_alert_monitor
from app.platform_admin.alert_service import (
    ALERT_TYPES,
    AlertEvent,
    deliver_alert,
    list_alert_history,
    mask_webhook_url,
)
from app.platform_admin.models import PlatformUser, PlatformUserMfa, PlatformMfaChallenge
from app.database import utcnow
from app.platform_admin import journal
from app.platform_admin.dev_validation_lab_admin import build_dev_validation_admin_status
from app.platform_admin.health_summary import build_admin_health_summary
from app.platform_admin.maintenance_health import build_maintenance_health
from app.platform_admin.config_json_diff import diff_json
from app.platform_admin.config_rollback_service import (
    ConfigSnapshotApplyError, _capture_live, apply_versioned_snapshot,
    current_entity_config_version,
)
from app.platform_admin.config_safe_rollback_preview import build_safe_rollback_readiness
from app.security.secrets import mask_config_payload
from app.platform_admin.repository import (
    count_administrators,
    count_audit_events,
    count_config_versions,
    get_alert_settings_row,
    get_config_version_by_id,
    get_display_settings_row,
    get_https_config_row,
    get_network_config_row,
    get_retention_policy_row,
    get_user_by_id,
    get_user_by_username,
    list_audit_events,
    list_config_versions,
    list_users,
)
from app.platform_admin.schemas import (
    AdminHealthSummaryResponse,
    AdminPasswordChange,
    AlertHistoryItem,
    AlertHistoryListResponse,
    AlertRuleState,
    AlertSettingsRead,
    AlertSettingsUpdate,
    AlertTestRequest,
    AlertTestResponse,
    AuditEventRead,
    AuditLogListResponse,
    DisplaySettingsRead,
    DisplaySettingsUpdate,
    ConfigJsonChangeItem,
    ConfigSnapshotApplyRequest,
    ConfigSafeRollbackPreviewResponse,
    ConfigSnapshotApplyResponse,
    ConfigVersionCompareResponse,
    ConfigVersionDetailResponse,
    ConfigVersionListResponse,
    ConfigVersionRead,
    HealthMetricRead,
    MaintenanceHealthResponse,
    DevValidationAdminStatusResponse,
    NetworkSettingsApplyResponse,
    NetworkSettingsRead,
    NetworkSettingsSaveResponse,
    NetworkSettingsUpdate,
    HttpsSettingsRead,
    HttpsSettingsSaveResponse,
    HttpsSettingsUpdate,
    PlatformUserCreate,
    PlatformUserRead,
    PlatformUserMfaResetRequest,
    PlatformUserUpdate,
    RetentionCleanupOutcomeItem,
    RetentionCleanupRunRequest,
    RetentionCleanupRunResponse,
    RetentionDataTypeBlock,
    RetentionPolicyRead,
    RetentionPolicyUpdate,
    SystemInfoResponse,
)
from app.platform_admin.network_config import (
    NetworkPortConfig,
    NetworkPortValidationError,
    read_platform_env_ports,
    validate_network_ports,
)
from app.platform_admin.native_nginx_dispatch import (
    NativeApplyOutcome,
    active_listener_ports,
    active_listener_state,
    request_native_nginx_apply,
)
from app.platform_admin.nginx_runtime import tls_ready_for_proxy
from app.platform_admin.validation import normalize_username, validate_dns_sans, validate_ip_sans
from app.scheduler.runtime_state import scheduler_uptime_seconds
from app.admin.support_bundle import build_support_bundle_zip_bytes
from app.auth.role_guard import ROLE_ADMINISTRATOR, require_roles, resolve_auth_context

router = APIRouter()


def _retention_block(r: object, cat: str) -> RetentionDataTypeBlock:
    raw_days = getattr(r, f"{cat}_retention_days", None)
    retention_days = int(raw_days) if raw_days is not None else 30
    return RetentionDataTypeBlock(
        retention_days=retention_days,
        enabled=bool(getattr(r, f"{cat}_enabled")),
        last_cleanup_at=getattr(r, f"{cat}_last_cleanup_at"),
        next_cleanup_at=getattr(r, f"{cat}_next_cleanup_at"),
        last_deleted_count=getattr(r, f"{cat}_last_deleted_count", None),
        last_duration_ms=getattr(r, f"{cat}_last_duration_ms", None),
        last_status=getattr(r, f"{cat}_last_status", None),
    )


def _retention_read(row: object) -> RetentionPolicyRead:
    r = row
    scheduler = get_cleanup_scheduler()
    scheduler_active = bool(scheduler and scheduler.is_running())
    scheduler_started_at = scheduler.started_at if scheduler else None
    scheduler_last_tick_at = scheduler.last_tick_at() if scheduler else None
    scheduler_last_summary = scheduler.last_outcome_summary() if scheduler else None
    if bool(r.cleanup_scheduler_enabled) and scheduler_active:
        msg = (
            "Retention cleanup scheduler is active. Cleanup runs on the configured interval"
            " and on demand."
        )
    elif not bool(r.cleanup_scheduler_enabled):
        msg = "Retention cleanup scheduler is disabled in the retention policy."
    else:
        msg = "Retention cleanup scheduler is not running. Check the datarelay-control-scheduler service."
    return RetentionPolicyRead(
        logs=_retention_block(r, "logs"),
        runtime_metrics=_retention_block(r, "runtime_metrics"),
        preview_cache=_retention_block(r, "preview_cache"),
        backup_temp=_retention_block(r, "backup_temp"),
        cleanup_scheduler_active=scheduler_active,
        cleanup_scheduler_enabled=bool(r.cleanup_scheduler_enabled),
        cleanup_interval_minutes=int(r.cleanup_interval_minutes or 60),
        cleanup_batch_size=int(r.cleanup_batch_size or 5000),
        scheduler_started_at=scheduler_started_at,
        scheduler_last_tick_at=scheduler_last_tick_at,
        scheduler_last_summary=scheduler_last_summary,
        cleanup_engine_message=msg,
        delivery_logs_scheduler_metrics=_scheduler_delivery_logs_metrics(),
    )


def _scheduler_delivery_logs_metrics() -> dict[str, Any] | None:
    sched = get_cleanup_scheduler()
    if sched is None:
        return None
    fn = getattr(sched, "delivery_logs_cleanup_metrics", None)
    if not callable(fn):
        return None
    try:
        return fn()
    except Exception:
        return None


def _mask_email_for_display(email: str | None) -> str | None:
    """``alice@example.com`` -> ``a****@example.com`` (domain kept, local part hidden)."""

    value = (email or "").strip()
    if not value:
        return None
    if "@" not in value:
        return "********"
    local, _, domain = value.rpartition("@")
    return f"{local[:1]}****@{domain}" if local else f"****@{domain}"


_ALERT_SENSITIVE_FIELDS = frozenset({"webhook_url", "slack_webhook_url", "email_to"})


def _alert_update_audit_details(payload: AlertSettingsUpdate) -> dict[str, object]:
    """Audit details for an alert settings change without the webhook URLs / e-mail address."""

    out: dict[str, object] = {}
    for key, value in payload.model_dump(exclude_unset=True).items():
        if key in _ALERT_SENSITIVE_FIELDS:
            out[key] = "<set>" if value else "<cleared>"
        else:
            out[key] = value
    return out


def _alert_reveals_secrets(request: Request) -> bool:
    """Only an Administrator (who may manage alert settings) sees the webhook URLs and e-mail in clear.

    This reads the already-resolved principal; it does not change who may call the endpoint.
    Any failure to resolve the principal fails closed (masked).
    """

    try:
        return resolve_auth_context(request).role == ROLE_ADMINISTRATOR
    except Exception:
        return False


def _alert_read(row: object, *, reveal: bool = False) -> AlertSettingsRead:
    raw_rules = list(row.rules_json or [])
    rules: list[AlertRuleState] = []
    for item in raw_rules:
        if not isinstance(item, dict):
            continue
        try:
            rules.append(AlertRuleState.model_validate(item))
        except Exception:
            continue
    wh = (row.webhook_url or "").strip()
    sl = (row.slack_webhook_url or "").strip()
    em = (row.email_to or "").strip()
    channel_status = {
        "webhook": "configured" if wh else "not_configured",
        "slack": "configured" if sl else "not_configured",
        "email": "configured" if em else "not_configured",
    }
    notification_delivery = {
        "webhook": "implemented",
        "slack": "planned",
        "email": "planned",
    }
    return AlertSettingsRead(
        rules=rules,
        webhook_url=row.webhook_url if reveal else mask_webhook_url(wh or None),
        slack_webhook_url=row.slack_webhook_url if reveal else mask_webhook_url(sl or None),
        email_to=row.email_to if reveal else _mask_email_for_display(em),
        channel_status=channel_status,
        notification_delivery=notification_delivery,
        cooldown_seconds=int(getattr(row, "cooldown_seconds", 600) or 600),
        monitor_enabled=bool(getattr(row, "monitor_enabled", True)),
    )


def _http_error(
    code: str,
    message: str,
    status_code: int = HTTP_422_UNPROCESSABLE_CONTENT,
    *,
    extra: dict[str, Any] | None = None,
) -> HTTPException:
    detail: dict[str, Any] = {"error_code": code, "message": message}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


def _tls_paths() -> tuple[Path, Path]:
    cert = Path(settings.GDC_TLS_CERT_PATH).expanduser()
    key = Path(settings.GDC_TLS_KEY_PATH).expanduser()
    if not cert.is_absolute():
        cert = Path.cwd() / cert
    if not key.is_absolute():
        key = Path.cwd() / key
    return cert, key


def _raw_browser_host(request: Request) -> str:
    x = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    if x:
        return x
    return (request.headers.get("host") or "127.0.0.1").strip() or "127.0.0.1"


def _hostname_for_https_link(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return "127.0.0.1"
    if raw.startswith("["):
        end = raw.find("]")
        return raw[: end + 1] if end != -1 else raw
    if raw.count(":") > 1:
        return raw
    if raw.count(":") == 1:
        host, port = raw.rsplit(":", 1)
        if port.isdigit():
            return host
    return raw


def _browser_http_url(request: Request, *, http_port: int) -> str:
    host = _hostname_for_https_link(_raw_browser_host(request))
    if int(http_port) in (0, 80):
        return f"http://{host}"
    return f"http://{host}:{int(http_port)}"


def _browser_https_url(request: Request, *, https_port: int) -> str | None:
    host = _hostname_for_https_link(_raw_browser_host(request))
    if int(https_port) in (0, 443):
        return f"https://{host}"
    return f"https://{host}:{int(https_port)}"


def _build_current_access_url(request: Request, *, https_enabled: bool) -> str:
    scheme = "https" if https_enabled else "http"
    xf_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if xf_proto in ("http", "https"):
        scheme = xf_proto
    raw = _raw_browser_host(request)
    if "://" in raw:
        return raw
    host = _hostname_for_https_link(raw)
    port = request.url.port
    if not port and ":" in raw:
        try:
            port = int(raw.rsplit(":", maxsplit=1)[-1])
        except ValueError:
            port = None
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def _reconnect_url(
    request: Request, *, outcome: NativeApplyOutcome, redirect: bool, ports: NetworkPortConfig
) -> str | None:
    """Where the UI answers now, when the listener the browser came through is gone or redirects."""

    if not outcome.applied:
        return None
    on_https = _build_current_access_url(request, https_enabled=False).startswith("https://")
    if on_https and not outcome.tls_active:
        return _browser_http_url(request, http_port=ports.http_port)
    if not on_https and outcome.tls_active and redirect:
        return _browser_https_url(request, https_port=ports.https_port)
    return None


def _effective_cert_expiry(row: object, cert_path: Path) -> datetime | None:
    if getattr(row, "cert_not_after", None):
        return row.cert_not_after
    return read_certificate_not_after_pem(cert_path)


def _compute_proxy_status(row: object) -> Literal["ok", "degraded", "unknown", "not_configured"]:
    """Status of the last native nginx apply recorded for the HTTPS settings row."""

    last_ok = getattr(row, "proxy_last_reload_ok", None)
    if last_ok is False:
        return "degraded"
    if last_ok is None:
        return "unknown"
    return "ok"


def _mask_database_url(url: str) -> str:
    try:
        p = urlparse(url)
        if p.password:
            netloc = p.netloc.replace(f":{p.password}@", ":****@")
            return p._replace(netloc=netloc).geturl()
    except Exception:
        pass
    return "****"


def _mask_config_version_snapshot(entity_type: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    """Defense-in-depth masking for config-version API responses (covers legacy rows)."""

    mask_all_headers = str(entity_type or "") == "DESTINATION_CONFIG"
    return mask_config_payload(snapshot, mask_all_header_values=mask_all_headers)


def _effective_network_ports(row: object) -> NetworkPortConfig:
    live = active_listener_ports()
    if live is not None:
        try:
            return validate_network_ports(*live)
        except NetworkPortValidationError:
            pass
    env_cfg = read_platform_env_ports()
    if env_cfg is not None:
        return env_cfg
    return validate_network_ports(getattr(row, "http_port"), getattr(row, "https_port"))


def _network_read(row: object, *, restart_required: bool = False) -> NetworkSettingsRead:
    cfg = _effective_network_ports(row)
    return NetworkSettingsRead(
        http_port=cfg.http_port,
        https_port=cfg.https_port,
        env_example={
            "GDC_HTTP_PORT": str(cfg.http_port),
            "GDC_HTTPS_PORT": str(cfg.https_port),
        },
        restart_required=restart_required,
    )


def _record_native_apply(https_row: object, outcome: NativeApplyOutcome) -> None:
    """Persist the last native apply outcome; only an applied result is success."""

    https_row.proxy_last_reload_at = utcnow()
    https_row.proxy_last_reload_ok = True if outcome.applied else (None if outcome.status == "pending" else False)
    https_row.proxy_last_reload_detail = (f"{outcome.status}: {outcome.message}")[:1024]
    https_row.proxy_last_https_effective = outcome.tls_active if outcome.applied else None


def _apply_native_listeners(db: Session, *, http_port: int, https_port: int) -> NativeApplyOutcome:
    """Ask the native nginx apply helper to apply the authoritative Admin settings."""

    https_row = get_https_config_row(db)
    cert_path, key_path = _tls_paths()
    tls_requested = bool(https_row.enabled)
    if tls_requested:
        tls_ok, _ = tls_ready_for_proxy(cert_path, key_path)
        tls_requested = bool(tls_ok)
    outcome = request_native_nginx_apply(
        tls_enabled=tls_requested,
        redirect_http_to_https=bool(https_row.redirect_http_to_https),
        http_port=http_port,
        https_port=https_port,
    )
    _record_native_apply(https_row, outcome)
    db.flush()
    return outcome


@router.get("/network-settings", response_model=NetworkSettingsRead)
def read_network_settings(
    db: Session = Depends(get_db),
    _admin: str = Depends(require_roles(ROLE_ADMINISTRATOR)),
) -> NetworkSettingsRead:
    row = get_network_config_row(db)
    return _network_read(row)


@router.put("/network-settings", response_model=NetworkSettingsSaveResponse)
def update_network_settings(
    payload: NetworkSettingsUpdate,
    request: Request,
    db: Session = Depends(get_db),
    _admin: str = Depends(require_roles(ROLE_ADMINISTRATOR)),
) -> NetworkSettingsSaveResponse:
    try:
        cfg = validate_network_ports(payload.http_port, payload.https_port)
    except NetworkPortValidationError as exc:
        raise _http_error("NETWORK_PORT_INVALID", str(exc)) from exc

    row = get_network_config_row(db)
    row.http_port = cfg.http_port
    row.https_port = cfg.https_port
    journal.record_audit_event(
        db,
        action="NETWORK_SETTINGS_UPDATED",
        actor_username="system",
        request=request,
        details={
            "http_port": cfg.http_port,
            "https_port": cfg.https_port,
            "restart_required": True,
        },
    )
    db.commit()
    # Echo the requested (saved) ports; the env file keeps the applied ones
    # until the native apply helper reconfigures nginx.
    return NetworkSettingsSaveResponse(
        http_port=cfg.http_port,
        https_port=cfg.https_port,
        env_example={"GDC_HTTP_PORT": str(cfg.http_port), "GDC_HTTPS_PORT": str(cfg.https_port)},
        restart_required=True,
    )


@router.post("/network-settings/apply", response_model=NetworkSettingsApplyResponse)
def apply_network_settings(
    request: Request,
    db: Session = Depends(get_db),
    _admin: str = Depends(require_roles(ROLE_ADMINISTRATOR)),
) -> NetworkSettingsApplyResponse:
    row = get_network_config_row(db)
    # The saved row is the requested configuration; the native env file holds
    # what is currently applied.
    cfg = validate_network_ports(row.http_port, row.https_port)
    outcome = _apply_native_listeners(db, http_port=cfg.http_port, https_port=cfg.https_port)
    journal.record_audit_event(
        db,
        action="NETWORK_SETTINGS_APPLY_NATIVE_NGINX",
        actor_username="system",
        request=request,
        details={
            "request_id": outcome.request_id,
            "status": outcome.status,
            "http_port": cfg.http_port,
            "https_port": cfg.https_port,
            "https_effective": outcome.tls_active,
        },
    )
    db.commit()
    if outcome.applied:
        message = "Listener settings applied. Reconnect using the configured HTTP/HTTPS port if the browser disconnects."
    elif outcome.status == "pending":
        message = "Listener settings were queued for the native nginx apply helper; the result is not available yet."
    else:
        message = outcome.message
    return NetworkSettingsApplyResponse(
        success=outcome.applied,
        status=outcome.status,
        request_id=outcome.request_id,
        nginx_test_output=outcome.nginx_test_output,
        message=message,
    )


@router.get("/https-settings", response_model=HttpsSettingsRead)
def read_https_settings(request: Request, db: Session = Depends(get_db)) -> HttpsSettingsRead:
    row = get_https_config_row(db)
    network_cfg = _effective_network_ports(get_network_config_row(db))
    ips = list(row.certificate_ip_addresses or [])
    dns = list(row.certificate_dns_names or [])
    cert_path, key_path = _tls_paths()
    if not ips and not dns:
        # The installer made the certificate; an administrator who adds a name must see the
        # names that saving would replace.
        ips, dns = read_certificate_names_pem(cert_path)
    current = _build_current_access_url(request, https_enabled=bool(row.enabled))
    health_ok: bool | None = None

    tls_ok, _ = tls_ready_for_proxy(cert_path, key_path) if row.enabled else (False, "")
    https_listener = bool(
        row.enabled
        and tls_ok
        and getattr(row, "proxy_last_https_effective", None) is True
        and getattr(row, "proxy_last_reload_ok", None) is not False
    )
    http_listener = True
    redirect_configured = bool(row.redirect_http_to_https)
    native_state = active_listener_state()
    if native_state is not None:
        # The root helper records what nginx really serves. The installer sets the listener up
        # without an apply request, so the saved row alone said "TLS pending" (BFS F-1320).
        https_listener = native_state["tls_active"]
        redirect_configured = native_state["redirect_http_to_https"]

    redirect_effective = bool(redirect_configured and https_listener)
    proxy_status: Literal["ok", "degraded", "unknown", "not_configured"] = _compute_proxy_status(row)
    fb = "fell back" in (getattr(row, "proxy_last_reload_detail", None) or "").lower()

    return HttpsSettingsRead(
        enabled=bool(row.enabled),
        certificate_ip_addresses=ips,
        certificate_dns_names=dns,
        redirect_http_to_https=bool(row.redirect_http_to_https),
        certificate_valid_days=int(row.certificate_valid_days or 365),
        current_access_url=current,
        https_active=https_listener,
        certificate_not_after=_effective_cert_expiry(row, cert_path),
        restart_required_after_save=False,
        http_listener_active=http_listener,
        https_listener_active=https_listener,
        redirect_http_to_https_effective=redirect_effective,
        proxy_status=proxy_status,
        proxy_health_ok=health_ok,
        proxy_last_reload_at=getattr(row, "proxy_last_reload_at", None),
        proxy_last_reload_ok=getattr(row, "proxy_last_reload_ok", None),
        proxy_last_reload_detail=getattr(row, "proxy_last_reload_detail", None),
        proxy_fallback_to_http_last=fb,
        browser_http_url=_browser_http_url(request, http_port=network_cfg.http_port),
        browser_https_url=_browser_https_url(request, https_port=network_cfg.https_port) if row.enabled else None,
    )


@router.put("/https-settings", response_model=HttpsSettingsSaveResponse)
def update_https_settings(payload: HttpsSettingsUpdate, request: Request, db: Session = Depends(get_db)) -> HttpsSettingsSaveResponse:
    try:
        ips = validate_ip_sans(payload.certificate_ip_addresses)
        dns = validate_dns_sans(payload.certificate_dns_names)
    except ValueError as exc:
        raise _http_error("HTTPS_SAN_INVALID", str(exc)) from exc

    if payload.enabled and not ips and not dns:
        raise _http_error(
            "HTTPS_SAN_REQUIRED",
            "When HTTPS is enabled, provide at least one certificate IP or DNS SAN.",
        )

    row = get_https_config_row(db)
    row.enabled = payload.enabled
    row.certificate_ip_addresses = ips
    row.certificate_dns_names = dns
    row.redirect_http_to_https = payload.redirect_http_to_https
    row.certificate_valid_days = payload.certificate_valid_days

    cert_path, key_path = _tls_paths()
    cert_not_after: datetime | None = None
    if payload.enabled:
        if payload.regenerate_certificate:
            backup_tls_pem_files(cert_path, key_path)
            try:
                cert_not_after = generate_self_signed_certificate(
                    ip_sans=ips,
                    dns_sans=dns,
                    valid_days=payload.certificate_valid_days,
                    cert_path=cert_path,
                    key_path=key_path,
                )
            except Exception as exc:
                raise _http_error("HTTPS_CERT_GENERATION_FAILED", str(exc), status.HTTP_500_INTERNAL_SERVER_ERROR) from exc
            row.cert_generated_at = utcnow()
        else:
            ok_pair, msg = verify_tls_pem_pair(cert_path, key_path)
            if not ok_pair:
                raise _http_error("HTTPS_CERT_INVALID", msg or "invalid TLS PEM material", status.HTTP_422_UNPROCESSABLE_CONTENT)
            cert_not_after = read_certificate_not_after_pem(cert_path)
        row.cert_not_after = cert_not_after
    else:
        row.cert_not_after = None
        row.cert_generated_at = None

    journal.record_audit_event(
        db,
        action="HTTPS_SETTINGS_UPDATED",
        actor_username="system",
        request=request,
        details={
            "enabled": payload.enabled,
            "redirect_http_to_https": payload.redirect_http_to_https,
            "certificate_valid_days": payload.certificate_valid_days,
            "regenerate_certificate": payload.regenerate_certificate,
        },
    )
    # From here on the row is the administrator's choice. Without this mark the next read would
    # take the live listener state again and silently undo a first "HTTPS off" (BFS F-1417).
    row.proxy_last_reload_at = utcnow()
    row.proxy_last_reload_ok = None
    row.proxy_last_reload_detail = "requested: waiting for the native nginx apply helper."
    db.commit()

    network_row = get_network_config_row(db)
    ports = _effective_network_ports(network_row)
    outcome = _apply_native_listeners(db, http_port=ports.http_port, https_port=ports.https_port)
    db.commit()

    fell_back = bool(outcome.applied and payload.enabled and not outcome.tls_active)
    if outcome.applied and fell_back:
        msg = (
            "HTTPS settings saved; the TLS listener did not validate and nginx was applied HTTP-only "
            "so the UI stays reachable."
        )
    elif outcome.applied:
        msg = "HTTPS settings saved and nginx was reconfigured."
    elif outcome.status == "pending":
        msg = "HTTPS settings saved and queued for the native nginx apply helper; the result is not available yet."
    else:
        msg = f"HTTPS settings saved, but nginx was not reconfigured: {outcome.message}"

    return HttpsSettingsSaveResponse(
        certificate_not_after=cert_not_after,
        restart_required=not outcome.applied,
        message=msg,
        proxy_reload_applied=outcome.applied,
        proxy_https_effective=outcome.tls_active if outcome.applied else None,
        proxy_fallback_to_http=fell_back,
        reconnect_url=_reconnect_url(
            request, outcome=outcome, redirect=bool(payload.redirect_http_to_https), ports=ports
        ),
    )


@router.get("/users", response_model=list[PlatformUserRead])
def read_users(db: Session = Depends(get_db)) -> list[PlatformUserRead]:
    users = list_users(db)
    if not users:
        return []
    enabled_ids = {
        int(row.user_id)
        for row in db.query(PlatformUserMfa).filter(
            PlatformUserMfa.user_id.in_([int(u.id) for u in users]),
            PlatformUserMfa.required.is_(True),
        ).all()
    }
    return [
        PlatformUserRead.model_validate(u).model_copy(
            update={"mfa_enabled": int(u.id) in enabled_ids},
        )
        for u in users
    ]


@router.post("/users", response_model=PlatformUserRead, status_code=status.HTTP_201_CREATED)
def create_user(
    payload: PlatformUserCreate,
    request: Request,
    db: Session = Depends(get_db),
    _admin: str = Depends(require_roles(ROLE_ADMINISTRATOR)),
) -> PlatformUserRead:
    try:
        username = normalize_username(payload.username)
    except ValueError as exc:
        raise _http_error("USER_USERNAME_INVALID", str(exc)) from exc

    # Usernames that differ only by letter case are the same person to an operator (F-201). Login
    # matching is unchanged; this only stops creating look-alike accounts.
    existing = (
        db.query(PlatformUser.username)
        .filter(func.lower(PlatformUser.username) == username.lower())
        .first()
    )
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "USER_USERNAME_TAKEN",
                "message": f"username already exists: {existing[0]} (usernames are compared without regard to letter case)",
            },
        )

    user = PlatformUser(
        username=username,
        password_hash=get_password_hash(payload.password),
        role=payload.role,
        status="ACTIVE",
        # F-202: the administrator who typed the initial password must not keep knowing it; the
        # account owner has to choose their own password at first sign-in.
        must_change_password=True,
    )
    db.add(user)
    try:
        db.flush()
        journal.record_audit_event(
            db,
            action="USER_CREATED",
            actor_username="system",
            request=request,
            entity_type="PLATFORM_USER",
            entity_id=int(user.id),
            entity_name=username,
            details={"role": payload.role, "must_change_password": True},
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error_code": "USER_USERNAME_TAKEN", "message": f"username already exists: {username}"},
        ) from exc
    db.refresh(user)
    return PlatformUserRead.model_validate(user)


@router.patch("/users/{user_id}", response_model=PlatformUserRead)
def update_user(
    user_id: int,
    payload: PlatformUserUpdate,
    request: Request,
    db: Session = Depends(get_db),
    _admin: str = Depends(require_roles(ROLE_ADMINISTRATOR)),
) -> PlatformUserRead:
    user = get_user_by_id(db, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"error_code": "USER_NOT_FOUND", "message": "user not found"})

    if payload.role is not None or payload.status is not None:
        was_admin = user.role == "ADMINISTRATOR" and user.status == "ACTIVE"
        new_role = payload.role if payload.role is not None else user.role
        new_status = payload.status if payload.status is not None else user.status
        if was_admin and (new_role != "ADMINISTRATOR" or new_status != "ACTIVE"):
            if count_administrators(db) <= 1:
                raise _http_error("USER_LAST_ADMIN", "Cannot demote or disable the last active Administrator.")

    bump_token_version = False
    if payload.password is not None:
        user.password_hash = get_password_hash(payload.password)
        # F-202: an administrator-set password is temporary; force the owner to replace it.
        user.must_change_password = True
        bump_token_version = True
    if payload.role is not None and payload.role != user.role:
        user.role = payload.role
        bump_token_version = True
    if payload.status is not None and payload.status != user.status:
        user.status = payload.status
        if payload.status != "ACTIVE":
            bump_token_version = True
    if payload.timezone is not None:
        from app.platform_admin.timezone_util import validate_iana_timezone

        user.timezone = validate_iana_timezone(payload.timezone) if str(payload.timezone).strip() else None

    if bump_token_version:
        user.token_version = int(getattr(user, "token_version", 1) or 1) + 1

    details = payload.model_dump(exclude_unset=True, exclude={"password": True})
    if payload.password is not None:
        details["password_rotated"] = True
        details["must_change_password"] = True
    if bump_token_version:
        details["token_version_bumped"] = True
    journal.record_audit_event(
        db,
        action="USER_UPDATED",
        actor_username="system",
        request=request,
        entity_type="PLATFORM_USER",
        entity_id=int(user.id),
        entity_name=user.username,
        details=details,
    )
    db.commit()
    db.refresh(user)
    return PlatformUserRead.model_validate(user)


@router.post("/users/{user_id}/mfa/reset", status_code=status.HTTP_204_NO_CONTENT)
def reset_user_mfa(
    user_id: int,
    payload: PlatformUserMfaResetRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> None:
    """Privileged, password-confirmed recovery for a lost authenticator.

    Unlike self enrollment, this is an administrator-only user-management
    operation. It NEVER returns a seed or recovery code and cannot silently
    downgrade an account using an expired JWT.
    """
    ctx = resolve_auth_context(request)
    if ctx.source != "jwt" or ctx.role != ROLE_ADMINISTRATOR or ctx.user_id is None:
        raise HTTPException(status_code=401, detail={
            "error_code": "AUTH_REQUIRED",
            "message": "An authenticated Administrator session is required.",
        })
    actor_id = int(ctx.user_id)
    # Deterministic user-row ordering avoids deadlocks for simultaneous
    # cross-administrator resets. Challenge verification also acquires the
    # target user row before its MFA row.
    locked_users: dict[int, PlatformUser | None] = {}
    for ident in sorted({actor_id, int(user_id)}):
        locked_users[ident] = db.query(PlatformUser).filter(
            PlatformUser.id == ident,
        ).with_for_update().populate_existing().one_or_none()
    actor = locked_users[actor_id]
    target = locked_users[int(user_id)]
    if (
        actor is None or actor.status != "ACTIVE"
        or actor.role != ROLE_ADMINISTRATOR
        or ctx.token_version is None
        or int(actor.token_version or 1) != ctx.token_version
    ):
        db.rollback()
        raise HTTPException(status_code=401, detail={
            "error_code": "AUTH_TOKEN_REVOKED", "message": "Sign in again.",
        })
    if target is None:
        db.rollback()
        raise HTTPException(status_code=404, detail={
            "error_code": "USER_NOT_FOUND", "message": "User not found.",
        })
    if payload.confirm_username.strip() != target.username:
        db.rollback()
        raise HTTPException(status_code=400, detail={
            "error_code": "MFA_RESET_CONFIRMATION_MISMATCH",
            "message": "Type the exact account username to confirm.",
        })
    actor_mfa = db.query(PlatformUserMfa).filter(
        PlatformUserMfa.user_id == actor_id,
    ).one_or_none()
    if actor_mfa and actor_mfa.required and not ctx.mfa_verified:
        db.rollback()
        raise HTTPException(status_code=403, detail={
            "error_code": "MFA_REQUIRED", "message": "Sign in with MFA first.",
        })
    ip = client_ip_from_request(request)
    check_login_allowed(username=actor.username, ip=ip)
    if not verify_password(payload.current_password, actor.password_hash):
        record_login_failure(username=actor.username, ip=ip)
        db.rollback()
        raise HTTPException(status_code=400, detail={
            "error_code": "MFA_RESET_DENIED",
            "message": "Administrator password verification failed.",
        })
    target_mfa = db.query(PlatformUserMfa).filter(
        PlatformUserMfa.user_id == int(user_id),
    ).with_for_update().one_or_none()
    if target_mfa is None or not target_mfa.required:
        db.rollback()
        raise HTTPException(status_code=409, detail={
            "error_code": "MFA_NOT_ENABLED",
            "message": "The target account does not have MFA enabled.",
        })
    target_mfa.required = False
    target_mfa.secret_ciphertext = None
    target_mfa.pending_secret_ciphertext = None
    target_mfa.pending_expires_at = None
    target_mfa.last_counter = -1
    target_mfa.recovery_hashes_json = []
    target_mfa.failed_attempts = 0
    target_mfa.failure_window_started_at = None
    target_mfa.locked_until = None
    target.token_version = int(target.token_version or 1) + 1
    # Challenge users may be verifying in another transaction. Skip those
    # locked challenge rows to avoid the proof->user row-lock inversion;
    # the token-version bump and MFA-off state invalidate them regardless.
    free_hashes = [
        token_hash for (token_hash,) in db.query(PlatformMfaChallenge.token_hash).filter(
            PlatformMfaChallenge.user_id == int(user_id),
        ).with_for_update(skip_locked=True).all()
    ]
    if free_hashes:
        db.query(PlatformMfaChallenge).filter(
            PlatformMfaChallenge.token_hash.in_(free_hashes),
        ).delete(synchronize_session=False)
    journal.record_audit_event(
        db, action="MFA_ADMIN_RESET", actor_username=actor.username,
        actor_user_id=int(actor.id), entity_type="PLATFORM_USER",
        entity_id=int(target.id), entity_name=target.username,
        details={"mfa_disabled": True, "token_version_bumped": True,
                 "reason": "administrator_recovery"},
        request=request,
    )
    db.commit()
    return None


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    _admin: str = Depends(require_roles(ROLE_ADMINISTRATOR)),
) -> None:
    user = get_user_by_id(db, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"error_code": "USER_NOT_FOUND", "message": "user not found"})

    if user.role == "ADMINISTRATOR" and user.status == "ACTIVE" and count_administrators(db) <= 1:
        raise _http_error("USER_LAST_ADMIN", "Cannot delete the last active Administrator.", status.HTTP_400_BAD_REQUEST)

    uname = user.username
    uid = int(user.id)
    journal.record_audit_event(
        db,
        action="USER_DELETED",
        actor_username="system",
        request=request,
        entity_type="PLATFORM_USER",
        entity_id=uid,
        entity_name=uname,
        details={},
    )
    db.delete(user)
    db.commit()


@router.post("/password", status_code=status.HTTP_204_NO_CONTENT)
def change_password(payload: AdminPasswordChange, request: Request, db: Session = Depends(get_db)) -> None:
    try:
        username = normalize_username(payload.username)
    except ValueError as exc:
        raise _http_error("USER_USERNAME_INVALID", str(exc)) from exc

    user = get_user_by_username(db, username)
    if user is None or user.status != "ACTIVE":
        raise _http_error("USER_AUTH_FAILED", "Invalid username or password.", status.HTTP_400_BAD_REQUEST)

    if not verify_password(payload.current_password, user.password_hash):
        raise _http_error("USER_AUTH_FAILED", "Invalid username or password.", status.HTTP_400_BAD_REQUEST)

    user.password_hash = get_password_hash(payload.new_password)
    user.must_change_password = False
    user.token_version = int(getattr(user, "token_version", 1) or 1) + 1
    journal.record_audit_event(
        db,
        action="PASSWORD_CHANGED",
        actor_username=username,
        request=request,
        entity_type="PLATFORM_USER",
        entity_id=int(user.id),
        entity_name=username,
        details={"token_version_bumped": True},
    )
    db.commit()


@router.get("/system", response_model=SystemInfoResponse)
def system_info(db: Session = Depends(get_db)) -> SystemInfoResponse:
    masked = _mask_database_url(settings.DATABASE_URL)
    reachable = True
    db_version: str | None = None
    try:
        db.execute(text("SELECT 1"))
        db_version = str(db.execute(text("SELECT version()")).scalar() or "")
    except Exception:
        reachable = False

    now = datetime.now(timezone.utc)
    tz = os.environ.get("TZ") or datetime.now().astimezone().tzname()
    _su = scheduler_uptime_seconds()

    return SystemInfoResponse(
        app_name=settings.APP_NAME,
        app_version=API_IMPLEMENTATION_VERSION,
        app_env=settings.APP_ENV,
        python_version=sys.version.split()[0],
        database_reachable=reachable,
        database_url_masked=masked,
        platform=platform.platform(),
        server_time_utc=now,
        timezone=tz,
        database_version=db_version,
        uptime_seconds=float(_su) if _su is not None else None,
    )


@router.get("/retention-policy", response_model=RetentionPolicyRead)
def read_retention_policy(db: Session = Depends(get_db)) -> RetentionPolicyRead:
    row = get_retention_policy_row(db)
    return _retention_read(row)


@router.put("/retention-policy", response_model=RetentionPolicyRead)
def update_retention_policy(
    payload: RetentionPolicyUpdate, request: Request, db: Session = Depends(get_db)
) -> RetentionPolicyRead:
    row = get_retention_policy_row(db)
    data = payload.model_dump(exclude_unset=True)
    allowed = {
        "logs_retention_days",
        "logs_enabled",
        "runtime_metrics_retention_days",
        "runtime_metrics_enabled",
        "preview_cache_retention_days",
        "preview_cache_enabled",
        "backup_temp_retention_days",
        "backup_temp_enabled",
        "cleanup_scheduler_enabled",
        "cleanup_interval_minutes",
        "cleanup_batch_size",
    }
    for k, v in data.items():
        if k in allowed and hasattr(row, k):
            setattr(row, k, v)
    journal.record_audit_event(
        db,
        action="RETENTION_POLICY_UPDATED",
        actor_username="system",
        request=request,
        details=data,
    )
    db.commit()
    db.refresh(row)
    return _retention_read(row)


def _display_settings_read(row: object) -> DisplaySettingsRead:
    return DisplaySettingsRead(
        default_timezone=str(getattr(row, "default_timezone", None) or "UTC"),
        updated_at=getattr(row, "updated_at", None),
    )


@router.get("/display-settings", response_model=DisplaySettingsRead)
def read_display_settings(db: Session = Depends(get_db)) -> DisplaySettingsRead:
    row = get_display_settings_row(db)
    return _display_settings_read(row)


@router.put("/display-settings", response_model=DisplaySettingsRead)
def update_display_settings(
    payload: DisplaySettingsUpdate,
    request: Request,
    db: Session = Depends(get_db),
    _admin: str = Depends(require_roles(ROLE_ADMINISTRATOR)),
) -> DisplaySettingsRead:
    # F-192: the platform-wide default timezone is Administrator-only. The coarse rule lives in
    # ``route_access``; this dependency keeps the handler safe if it is mounted without that guard.
    tz = validate_iana_timezone(payload.default_timezone)
    row = get_display_settings_row(db)
    row.default_timezone = tz
    journal.record_audit_event(
        db,
        action="DISPLAY_SETTINGS_UPDATED",
        actor_username="system",
        request=request,
        details={"default_timezone": tz},
    )
    db.commit()
    db.refresh(row)
    return _display_settings_read(row)


@router.post("/retention-policy/run", response_model=RetentionCleanupRunResponse)
def run_retention_cleanup(
    payload: RetentionCleanupRunRequest | None = None,
    db: Session = Depends(get_db),
) -> RetentionCleanupRunResponse:
    """Trigger retention cleanup synchronously (Run cleanup now)."""

    triggered_at = utcnow()
    body = payload or RetentionCleanupRunRequest()
    categories = body.categories if body.categories else None
    outcomes = run_cleanup(
        db,
        categories=categories,
        dry_run=body.dry_run,
        actor_username="system",
        trigger="manual",
    )
    row = get_retention_policy_row(db)
    return RetentionCleanupRunResponse(
        dry_run=body.dry_run,
        triggered_at=triggered_at,
        outcomes=[
            RetentionCleanupOutcomeItem(
                category=o.category,
                status=o.status,
                enabled=o.enabled,
                dry_run=o.dry_run,
                matched_count=o.matched_count,
                deleted_count=o.deleted_count,
                duration_ms=o.duration_ms,
                retention_days=o.retention_days,
                cutoff=o.cutoff,
                message=o.message,
                notes=dict(o.notes or {}),
            )
            for o in outcomes
        ],
        policy=_retention_read(row),
    )


@router.get("/audit-log", response_model=AuditLogListResponse)
def read_audit_log(
    db: Session = Depends(get_db),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> AuditLogListResponse:
    total = count_audit_events(db)
    rows = list_audit_events(db, limit=limit, offset=offset)
    return AuditLogListResponse(total=total, items=[AuditEventRead.model_validate(r) for r in rows])


@router.get("/config-versions/compare", response_model=ConfigVersionCompareResponse)
def compare_config_versions(
    db: Session = Depends(get_db),
    left_id: int = Query(..., ge=1, description="platform_config_versions.id (left)"),
    right_id: int = Query(..., ge=1, description="platform_config_versions.id (right)"),
) -> ConfigVersionCompareResponse:
    left = get_config_version_by_id(db, left_id)
    right = get_config_version_by_id(db, right_id)
    if left is None or right is None:
        raise _http_error("CONFIG_VERSION_NOT_FOUND", "One or both config version rows were not found.", status.HTTP_404_NOT_FOUND)
    if str(left.entity_type) != str(right.entity_type) or int(left.entity_id) != int(right.entity_id):
        raise _http_error(
            "CONFIG_COMPARE_ENTITY_MISMATCH",
            "Compared rows must share the same entity_type and entity_id.",
            status.HTTP_400_BAD_REQUEST,
        )

    def _side_doc(row: object) -> dict:
        entity_type = str(getattr(row, "entity_type", "") or "")
        after = getattr(row, "snapshot_after_json", None)
        before = getattr(row, "snapshot_before_json", None)
        if after is not None:
            return _mask_config_version_snapshot(entity_type, dict(after))
        if before is not None:
            return _mask_config_version_snapshot(entity_type, dict(before))
        return {}

    changes = diff_json(_side_doc(left), _side_doc(right))
    return ConfigVersionCompareResponse(
        left_version_row_id=left_id,
        right_version_row_id=right_id,
        entity_type=str(left.entity_type),
        entity_id=int(left.entity_id),
        diff=[ConfigJsonChangeItem.model_validate(x) for x in changes],
    )


@router.get(
    "/config-versions/{row_id}/safe-rollback-preview",
    response_model=ConfigSafeRollbackPreviewResponse,
)
def read_safe_config_rollback_preview(
    row_id: int,
    request: Request,
    expected_version: int = Query(..., ge=1),
    target: Literal["before", "after"] = Query("before"),
    db: Session = Depends(get_db_read_bounded),
) -> ConfigSafeRollbackPreviewResponse:
    """Advisory PF-12A safe scalar diff; never changes configuration or audit."""
    row = get_config_version_by_id(db, row_id)
    if row is None:
        raise _http_error(
            "CONFIG_VERSION_NOT_FOUND",
            "Configuration version was not found.", status.HTTP_404_NOT_FOUND,
        )
    source = row.snapshot_before_json if target == "before" else row.snapshot_after_json
    if not isinstance(source, dict):
        raise _http_error(
            "CONFIG_SNAPSHOT_UNAVAILABLE",
            "This history row does not provide the requested snapshot.",
            HTTP_422_UNPROCESSABLE_CONTENT,
        )
    current_version = current_entity_config_version(
        db, entity_type=str(row.entity_type), entity_id=int(row.entity_id),
    )
    if current_version is None:
        raise _http_error(
            "CONFIG_CURRENT_REVISION_UNKNOWN",
            "Cannot verify the authoritative live revision.",
            status.HTTP_409_CONFLICT,
        )
    if target == "after" and int(row.version) == current_version:
        raise _http_error(
            "CONFIG_REVISION_IS_CURRENT",
            "This is the current revision. Choose an older revision to compare it with the current configuration.",
            HTTP_422_UNPROCESSABLE_CONTENT,
        )
    try:
        current = _capture_live(db, str(row.entity_type), int(row.entity_id))
        principal = getattr(getattr(request, "state", None), "auth", None)
        trusted_admin = bool(
            principal and getattr(principal, "source", None) == "jwt"
            and getattr(principal, "role", None) == "ADMINISTRATOR"
        )
        facts = build_safe_rollback_readiness(
            entity_type=str(row.entity_type),
            current_version=current_version,
            expected_version=expected_version,
            target_version=int(row.version),
            target_side=target,
            current_snapshot=current,
            target_snapshot=source,
            current_created_at=int(datetime.now(timezone.utc).timestamp()),
            target_created_at=int(row.created_at.timestamp()),
            actor_authorized=trusted_admin,
            recent_mfa_verified=bool(
                trusted_admin and getattr(principal, "mfa_verified", None) is True
            ),
        )
    except ConfigSnapshotApplyError as exc:
        raise _http_error(
            exc.error_code, str(exc), exc.http_status,
            extra=exc.details or None,
        ) from exc
    except (TypeError, ValueError) as exc:
        # Never echo untrusted snapshots or stored configuration values.
        raise _http_error(
            "CONFIG_SAFE_PREVIEW_UNAVAILABLE",
            "Current or historical configuration is not eligible for a safe scalar preview.",
            HTTP_422_UNPROCESSABLE_CONTENT,
        ) from exc
    return ConfigSafeRollbackPreviewResponse(
        source_version_row_id=int(row.id),
        target=target,
        **facts,
    )


@router.get("/config-versions/{row_id}", response_model=ConfigVersionDetailResponse)
def read_config_version_detail(row_id: int, db: Session = Depends(get_db)) -> ConfigVersionDetailResponse:
    row = get_config_version_by_id(db, row_id)
    if row is None:
        raise _http_error("CONFIG_VERSION_NOT_FOUND", f"config version not found: {row_id}", status.HTTP_404_NOT_FOUND)
    before = row.snapshot_before_json
    after = row.snapshot_after_json
    entity_type = str(row.entity_type)
    before_d = _mask_config_version_snapshot(entity_type, dict(before)) if before is not None else None
    after_d = _mask_config_version_snapshot(entity_type, dict(after)) if after is not None else None
    if before_d is not None or after_d is not None:
        inline = diff_json(before_d if before_d is not None else {}, after_d if after_d is not None else {})
    else:
        inline = []
    snaps = before_d is not None or after_d is not None
    return ConfigVersionDetailResponse(
        id=int(row.id),
        version=int(row.version),
        entity_type=str(row.entity_type),
        entity_id=int(row.entity_id),
        entity_name=row.entity_name,
        changed_by=str(row.changed_by),
        changed_at=row.created_at,
        summary=row.summary,
        snapshot_before=before_d,
        snapshot_after=after_d,
        diff_inline=[ConfigJsonChangeItem.model_validate(x) for x in inline],
        snapshots_available=snaps,
    )


@router.post("/config-versions/{row_id}/apply-snapshot", response_model=ConfigSnapshotApplyResponse)
def apply_config_version_snapshot(
    row_id: int,
    body: ConfigSnapshotApplyRequest,
    db: Session = Depends(get_db),
) -> ConfigSnapshotApplyResponse:
    row = get_config_version_by_id(db, row_id)
    if row is None:
        raise _http_error("CONFIG_VERSION_NOT_FOUND", f"config version not found: {row_id}", status.HTTP_404_NOT_FOUND)
    try:
        new_v, _ = apply_versioned_snapshot(
            db,
            version_row=row,
            target=body.target,
            expected_version=int(body.expected_version),
            actor_username="system",
        )
    except ConfigSnapshotApplyError as exc:
        raise _http_error(exc.error_code, str(exc), exc.http_status, extra=exc.details or None) from exc
    except ValueError as exc:
        raise _http_error("CONFIG_SNAPSHOT_APPLY_FAILED", str(exc), HTTP_422_UNPROCESSABLE_CONTENT) from exc
    return ConfigSnapshotApplyResponse(
        applied_target=body.target,
        source_version_row_id=int(row.id),
        source_monotonic_version=int(row.version),
        new_monotonic_version=int(new_v),
        message="Snapshot applied. A new configuration version row records the resulting state.",
    )


@router.get("/config-versions", response_model=ConfigVersionListResponse)
def read_config_versions(
    db: Session = Depends(get_db),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    entity_type: str | None = Query(None, description="Filter by entity_type (e.g. STREAM_CONFIG)."),
    entity_id: int | None = Query(None, ge=1, description="Filter by entity_id (requires entity_type)."),
) -> ConfigVersionListResponse:
    if entity_id is not None and entity_type is None:
        raise _http_error(
            "CONFIG_VERSION_FILTER_INVALID",
            "entity_id filter requires entity_type.",
            status.HTTP_400_BAD_REQUEST,
        )
    total = count_config_versions(db, entity_type=entity_type, entity_id=entity_id)
    rows = list_config_versions(db, limit=limit, offset=offset, entity_type=entity_type, entity_id=entity_id)
    return ConfigVersionListResponse(
        total=total,
        items=[
            ConfigVersionRead(
                id=int(r.id),
                version=int(r.version),
                entity_type=str(r.entity_type),
                entity_id=int(r.entity_id),
                entity_name=r.entity_name,
                changed_by=str(r.changed_by),
                changed_at=r.created_at,
                summary=r.summary,
            )
            for r in rows
        ],
    )


@router.get("/dev-validation/status", response_model=DevValidationAdminStatusResponse)
@router.get("/dev-validation/status/", response_model=DevValidationAdminStatusResponse, include_in_schema=False)
def read_dev_validation_lab_status(
    db: Session = Depends(get_db),
    _admin: str = Depends(require_roles(ROLE_ADMINISTRATOR)),
) -> DevValidationAdminStatusResponse:
    """Lab fixture expectations, live probes, dependency-missing lab streams, and validation summary."""

    raw = build_dev_validation_admin_status(db)
    return DevValidationAdminStatusResponse.model_validate(raw)


@router.get("/maintenance/health", response_model=MaintenanceHealthResponse)
def read_maintenance_health(
    db: Session = Depends(get_db),
    _admin: str = Depends(require_roles(ROLE_ADMINISTRATOR)),
) -> MaintenanceHealthResponse:
    """Read-only production maintenance snapshot (Administrator only)."""

    raw = build_maintenance_health(db)
    return MaintenanceHealthResponse.model_validate(raw)


@router.get("/support-bundle")
def download_support_bundle(
    db: Session = Depends(get_db),
    _admin: str = Depends(require_roles(ROLE_ADMINISTRATOR)),
) -> Response:
    """Download a ZIP of masked JSON diagnostics (administrator only; read-only)."""

    body, filename = build_support_bundle_zip_bytes(db)
    return Response(
        content=body,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/health-summary", response_model=AdminHealthSummaryResponse)
def read_admin_health_summary(db: Session = Depends(get_db)) -> AdminHealthSummaryResponse:
    raw = build_admin_health_summary(db)
    metrics = [HealthMetricRead.model_validate(m) for m in raw["metrics"]]
    return AdminHealthSummaryResponse(metrics_window_seconds=int(raw["metrics_window_seconds"]), metrics=metrics)


@router.get("/alert-settings", response_model=AlertSettingsRead)
def read_alert_settings(request: Request, db: Session = Depends(get_db)) -> AlertSettingsRead:
    row = get_alert_settings_row(db)
    return _alert_read(row, reveal=_alert_reveals_secrets(request))


@router.put("/alert-settings", response_model=AlertSettingsRead)
def update_alert_settings(
    payload: AlertSettingsUpdate, request: Request, db: Session = Depends(get_db)
) -> AlertSettingsRead:
    row = get_alert_settings_row(db)
    if payload.rules is not None:
        row.rules_json = [r.model_dump(mode="json") for r in payload.rules]
    if payload.webhook_url is not None:
        row.webhook_url = payload.webhook_url or None
    if payload.slack_webhook_url is not None:
        row.slack_webhook_url = payload.slack_webhook_url or None
    if payload.email_to is not None:
        row.email_to = payload.email_to or None
    if payload.cooldown_seconds is not None:
        row.cooldown_seconds = int(payload.cooldown_seconds)
    if payload.monitor_enabled is not None:
        row.monitor_enabled = bool(payload.monitor_enabled)
    journal.record_audit_event(
        db,
        action="ALERT_RULE_UPDATED",
        actor_username="system",
        request=request,
        details={"channels_updated": _alert_update_audit_details(payload)},
    )
    db.commit()
    db.refresh(row)
    return _alert_read(row, reveal=_alert_reveals_secrets(request))


@router.post("/alert-settings/test", response_model=AlertTestResponse)
def post_alert_settings_test(
    request: Request,
    payload: AlertTestRequest | None = None,
    db: Session = Depends(get_db),
) -> AlertTestResponse:
    """Send a synthetic alert through the configured webhook (test button)."""

    body = payload or AlertTestRequest()
    if body.alert_type not in ALERT_TYPES:
        raise _http_error("ALERT_TYPE_INVALID", f"unknown alert_type: {body.alert_type}")
    msg = (body.message or f"Test alert ({body.alert_type}) from Admin Settings").strip()
    event = AlertEvent(
        alert_type=body.alert_type,
        message=msg or f"Test alert ({body.alert_type})",
        trigger_source="manual_test",
    )
    result = deliver_alert(db, event, force=True)
    journal.record_audit_event(
        db,
        action="ALERT_TEST_DISPATCHED",
        actor_username="system",
        request=request,
        details={
            "alert_type": body.alert_type,
            "delivery_status": result.delivery_status,
            "http_status": result.http_status,
        },
    )
    db.commit()
    return AlertTestResponse(
        ok=bool(result.delivered),
        delivery_status=result.delivery_status,
        http_status=result.http_status,
        duration_ms=result.duration_ms,
        error_message=result.error_message,
        webhook_url_masked=result.webhook_url_masked,
        history_id=result.history_id,
    )


@router.get("/alert-history", response_model=AlertHistoryListResponse)
def read_alert_history(
    db: Session = Depends(get_db),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    alert_type: str | None = Query(None),
    stream_id: int | None = Query(None),
) -> AlertHistoryListResponse:
    total, rows = list_alert_history(
        db,
        limit=limit,
        offset=offset,
        alert_type=alert_type,
        stream_id=stream_id,
    )
    items = [AlertHistoryItem.model_validate(r) for r in rows]
    return AlertHistoryListResponse(total=total, items=items)
