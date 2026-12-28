"""Validation helpers for the native nginx HTTP/HTTPS listener ports.

The API never writes the native env file or reconfigures nginx: changes are
applied by the privileged native apply helper (``native_nginx_apply``).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.config import settings

DEFAULT_HTTP_PORT = 18080
DEFAULT_HTTPS_PORT = 18443
MIN_TCP_PORT = 1
MAX_TCP_PORT = 65535

# Ports reserved for platform services; the native API and PostgreSQL ports
# are additionally reserved by the native apply protocol. Ports 80 and 443
# intentionally remain allowed.
RESERVED_PLATFORM_PORTS = frozenset({5432, 55432, 8000, 8080, 8099, 5514})
REPO_ROOT = Path(__file__).resolve().parents[2]
PLATFORM_ENV_PATH = REPO_ROOT / ".env"


@dataclass(frozen=True)
class NetworkPortConfig:
    http_port: int
    https_port: int



class NetworkPortValidationError(ValueError):
    """Raised when native HTTP/HTTPS listener port settings are invalid."""


def parse_tcp_port(value: object, *, field_name: str) -> int:
    """Parse a TCP port from API/env input without accepting host:port mappings."""

    if isinstance(value, bool):
        raise NetworkPortValidationError(f"{field_name} must be a numeric TCP port.")
    if isinstance(value, int):
        port = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw.isdigit():
            raise NetworkPortValidationError(f"{field_name} must be a numeric TCP port.")
        port = int(raw, 10)
    else:
        raise NetworkPortValidationError(f"{field_name} must be a numeric TCP port.")

    if port < MIN_TCP_PORT or port > MAX_TCP_PORT:
        raise NetworkPortValidationError(f"{field_name} must be between 1 and 65535.")
    return port


def validate_network_ports(http_port: object, https_port: object) -> NetworkPortConfig:
    """Validate the native nginx HTTP/HTTPS listener ports."""

    http = parse_tcp_port(http_port, field_name="http_port")
    https = parse_tcp_port(https_port, field_name="https_port")

    if http == https:
        raise NetworkPortValidationError("http_port and https_port cannot be identical.")

    for field_name, port in (("http_port", http), ("https_port", https)):
        if port in RESERVED_PLATFORM_PORTS:
            raise NetworkPortValidationError(
                f"{field_name} conflicts with a reserved platform service port ({port})."
            )

    return NetworkPortConfig(http_port=http, https_port=https)


def read_platform_env_ports(*, env_path: Path | None = None) -> NetworkPortConfig | None:
    """Read the persisted listener ports from the native env file (read-only)."""

    env_path = Path(env_path or settings.GDC_PLATFORM_ENV_PATH or PLATFORM_ENV_PATH)
    if not env_path.exists():
        return None

    values: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, raw_value = stripped.split("=", 1)
        key = key.strip()
        if key not in {"GDC_HTTP_PORT", "GDC_HTTPS_PORT"}:
            continue
        values[key] = raw_value.strip().strip("\"'")

    if "GDC_HTTP_PORT" not in values or "GDC_HTTPS_PORT" not in values:
        return None
    try:
        return validate_network_ports(values["GDC_HTTP_PORT"], values["GDC_HTTPS_PORT"])
    except NetworkPortValidationError:
        return None
