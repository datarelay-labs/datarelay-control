"""Explicit native Control read-service entry point for an approved installation.

The normal product remains app.main:app. This factory never provisions a
client, creates grant tables, changes product permissions or enables effects.
"""
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, StrictStr
from sqlalchemy import inspect

from app.native_mcp.admission import AdmissionPolicy, admissions
from app.native_mcp.browser_consent import BrowserConsent, requests
from app.native_mcp.client_contract import _secure_url
from app.native_mcp.client_registry import ClientRegistry
from app.native_mcp.grant_store import (
    GrantStore, Lifetime, clients, client_revocations, grants, proofs,
)
from app.native_mcp.installed_read_host import build_installed_read_host
from app.native_mcp.product_authority import ProductAuthority


class InstallConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: StrictBool
    issuer: StrictStr
    code_lifetime: StrictInt
    access_lifetime: StrictInt
    absolute_lifetime: StrictInt
    browser_lifetime: StrictInt
    browser_capacity: StrictInt
    admission: dict[StrictStr, StrictInt]


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate install configuration key")
        result[key] = value
    return result


def load_install_config(path):
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(8193)
        if len(raw) > 8192:
            raise ValueError()
        config = InstallConfig.model_validate(json.loads(raw, object_pairs_hook=_unique))
        if type(config.enabled) is not bool or not config.enabled:
            raise ValueError()
        issuer = urlsplit(config.issuer)
        if (len(config.issuer) > 2044 or not _secure_url(config.issuer)
                or config.issuer != issuer.scheme + "://" + issuer.netloc
                or issuer.netloc != issuer.netloc.lower()
                or "*" in issuer.netloc or not issuer.netloc.isascii()):
            raise ValueError()
        lifetime = Lifetime(config.code_lifetime, config.access_lifetime, config.absolute_lifetime)
        admission = AdmissionPolicy(**config.admission)
        if not 1 <= config.browser_lifetime <= 900 or not 1 <= config.browser_capacity <= 10000:
            raise ValueError()
        return config, lifetime, admission
    except (OSError, TypeError, ValueError):
        raise ValueError("invalid explicit Control MCP installation configuration") from None


def require_grant_schema(engine):
    """Read-only preflight; never implicitly creates or repairs schema."""
    try:
        with engine.connect() as connection:
            inspector = inspect(connection)
            # Explicit runtime tables, independent of unrelated module imports.
            for table in (grants, proofs, clients, client_revocations, admissions, requests):
                columns = {column["name"] for column in inspector.get_columns(table.name)}
                if not {column.name for column in table.columns} <= columns:
                    raise ValueError()
    except Exception:
        raise RuntimeError("Control MCP grant schema is not ready") from None


def create_app():
    """Uvicorn --factory entry; explicit approved configuration is mandatory."""
    from app.config import settings
    from app.database import SessionLocal
    from app.main import app, _FRONTEND_DIST

    path = os.environ.get("CONTROL_MCP_INSTALL_CONFIG")
    if not path:
        raise ValueError("explicit Control MCP installation configuration required")
    config, lifetime, admission = load_install_config(path)
    if settings.REQUIRE_AUTH is not True or settings.AUTH_DEV_HEADER_TRUST is not False:
        raise ValueError("existing product authentication must be enforced")
    if not (_FRONTEND_DIST / "mcp-consent.html").is_file():
        raise ValueError("built consent entry is required")
    engine = SessionLocal.kw["bind"]
    require_grant_schema(engine)
    resource = config.issuer + "/mcp"
    authority = ProductAuthority(SessionLocal)
    store = GrantStore(engine, issuer=config.issuer, resource=resource,
                       lifetime=lifetime, current_identity=authority.current_identity,
                       enabled=lambda: config.enabled)
    registry = ClientRegistry(engine, issuer=config.issuer, resource=resource,
                              approve_metadata=lambda _: False, admission_policy=admission)
    browser = BrowserConsent(store=store, authority=authority,
                             lifetime=config.browser_lifetime, capacity=config.browser_capacity)
    return build_installed_read_host(product=app, store=store, registry=registry,
                                     browser=browser, frontend_dist=_FRONTEND_DIST)
