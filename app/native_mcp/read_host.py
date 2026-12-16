"""Compose the existing browser-consent, issuer and read resource surfaces.

Deployment supplies the exact issuer, existing grant/registry authority and
the existing authenticated consent UI. No default activation, new scope,
database initialization, server listener or product mount.
"""
from urllib.parse import urlsplit
from mcp.server.transport_security import TransportSecuritySettings
from app.native_mcp.browser_consent import BrowserConsent
from app.native_mcp.browser_consent_http import build_browser_consent_probe
from app.native_mcp.client_registry import ClientRegistry
from app.native_mcp.grant_store import GrantStore
from app.native_mcp.product_authority import ProductAuthority
from app.native_mcp.oauth_probe import build_oauth_issuer_probe
from app.native_mcp.product_dispatch import build_product_catalog_probe


def build_read_host(*, store, registry, browser, allow_registration=False):
    """One canonical read-only OAuth resource; no effect tool registration."""
    if (type(store) is not GrantStore or type(registry) is not ClientRegistry
            or type(browser) is not BrowserConsent or browser.store is not store
            or type(browser.authority) is not ProductAuthority
            or store.current_identity != browser.authority.current_identity
            or registry.engine is not store.engine or registry.issuer!=store.issuer
            or registry.resource!=store.resource or store.resource!=store.issuer+"/mcp"
            or type(allow_registration) is not bool):
        raise ValueError("exact existing read host authority required")
    from app.database import SessionLocal
    # Product read services use the product's existing catalog session.
    # Reject cross-catalog composition rather than use another tenant DB.
    if (browser.authority.session_factory.kw.get("bind") is not store.engine
            or SessionLocal.kw.get("bind") is not store.engine):
        raise ValueError("read host catalog mismatch")
    if urlsplit(store.issuer).path or urlsplit(store.issuer).query:
        raise ValueError("canonical root issuer required")

    async def no_direct_consent(request,binding):
        return None

    issuer=build_oauth_issuer_probe(store=store,clients=(),
        consume_consent=no_direct_consent,lookup_client=registry.lookup,
        register_client=registry.register_public if allow_registration else None)
    consent=build_browser_consent_probe(service=browser,registry=registry,origin=store.issuer)
    origin=urlsplit(store.issuer)
    if "*" in origin.netloc or origin.netloc!=origin.netloc.lower():
        raise ValueError("exact canonical host required")
    transport=TransportSecuritySettings(enable_dns_rebinding_protection=True,
        allowed_hosts=[origin.netloc],allowed_origins=[store.issuer])
    app=build_product_catalog_probe(store=store,authority=browser.authority,
                                    transport_security=transport)
    # The browser lifecycle owns the only /authorize route. Never leave the
    # legacy direct-consent path reachable via route order.
    added=[r for r in issuer.router.routes if r.path!="/authorize"]+list(consent.router.routes)
    paths={getattr(r,"path",None) for r in app.router.routes}
    if len({r.path for r in added})!=len(added) or paths & {r.path for r in added}:
        raise ValueError("ambiguous read host route")
    app.router.routes.extend(added)
    return app
