"""Isolated installed routing/lifespan contracts, without public activation."""
from contextlib import asynccontextmanager

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.native_mcp.installed_read_host import InstalledReadHost, READ_PATHS

ISSUER = "https://control.fixture.invalid"


def fixture_apps(events, *, extra=False):
    @asynccontextmanager
    async def product_life(_):
        events.append("product-start")
        try:
            yield {"product": True}
        finally:
            events.append("product-stop")

    @asynccontextmanager
    async def read_life(_):
        events.append("mcp-start")
        try:
            yield {"mcp": True}
        finally:
            events.append("mcp-stop")

    async def product(request):
        assert request.state.product
        return PlainTextResponse("product:" + request.url.path)

    async def read(request):
        assert request.state.mcp
        return PlainTextResponse("mcp:" + request.url.path)

    product_app = Starlette(routes=[Route("/{path:path}", product, methods=["GET", "POST"])],
                            lifespan=product_life)
    paths = READ_PATHS | ({"/register"} if extra else set())
    read_app = Starlette(routes=[Route(p, read, methods=["GET", "POST"]) for p in paths],
                         lifespan=read_life)
    return product_app, read_app


def test_same_origin_service_routes_and_disable(tmp_path):
    (tmp_path / "mcp-consent.html").write_text("<html>built consent</html>")
    events, enabled = [], [True]
    product, read = fixture_apps(events)
    host = InstalledReadHost(product=product, read_host=read, issuer=ISSUER,
                             enabled=lambda: enabled[0], frontend_dist=tmp_path)
    with TestClient(host, base_url=ISSUER) as client:
        for path in ("/api/v1/auth/login", "/assets/entry.js", "/health", "/streams"):
            assert client.get(path).text == "product:" + path
        for path in READ_PATHS:
            assert client.get(path).text == "mcp:" + path
        response = client.get("/consent")
        assert response.status_code == 200 and "built consent" in response.text
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["x-frame-options"] == "DENY"
        assert client.post("/consent").status_code == 405
        assert client.get("/register").status_code == 404
        assert client.get("/mcp/").status_code == 404
        assert client.get("/authorize", headers={"Host": "other.invalid"}).status_code == 421
        enabled[0] = False
        for path in READ_PATHS | {"/consent"}:
            assert client.get(path).status_code == 404
        assert client.get("/health").text == "product:/health"
    assert events == ["product-start", "mcp-start", "mcp-stop", "product-stop"]


def test_missing_consent_or_unknown_protocol_fails_closed(tmp_path):
    product, read = fixture_apps([])
    with pytest.raises(ValueError, match="built consent"):
        InstalledReadHost(product=product, read_host=read, issuer=ISSUER,
                          enabled=lambda: True, frontend_dist=tmp_path)
    (tmp_path / "mcp-consent.html").write_text("fixture")
    product, read = fixture_apps([], extra=True)
    with pytest.raises(ValueError, match="unexpected installed"):
        InstalledReadHost(product=product, read_host=read, issuer=ISSUER,
                          enabled=lambda: True, frontend_dist=tmp_path)



def install_values():
    return {"enabled": True, "issuer": ISSUER, "code_lifetime": 30,
            "access_lifetime": 60, "absolute_lifetime": 300,
            "browser_lifetime": 120, "browser_capacity": 2,
            "admission": {"window_seconds": 60, "registration_attempts": 100,
                          "retrieval_attempts": 100, "registry_capacity": 100,
                          "retrieval_concurrency": 8, "lease_seconds": 30}}


def test_explicit_install_config(tmp_path):
    import json
    from app.native_mcp.service import load_install_config
    path = tmp_path / "config.json"
    values = install_values()
    path.write_text(json.dumps(values))
    config, lifetime, admission = load_install_config(path)
    assert config.issuer == ISSUER and lifetime.absolute == 300
    assert admission.registry_capacity == 100
    for update in ({"enabled": False}, {"enabled": 1}, {"enabled": "true"},
                   {"issuer": ISSUER + "/prefix"}, {"issuer": ISSUER + "?"}, {"issuer": "http://remote.invalid"},
                   {"issuer": "https://*.invalid"}, {"browser_capacity": 0},
                   {"code_lifetime": 301}, {"unexpected": "not allowed"},
                   {"admission": {"window_seconds": 60}}):
        path.write_text(json.dumps(values | update))
        with pytest.raises(ValueError):
            load_install_config(path)
    path.write_text(json.dumps(values)[:-1] + ', "enabled": false}')
    with pytest.raises(ValueError):
        load_install_config(path)


def test_schema_preflight_never_creates_tables():
    from sqlalchemy import create_engine, inspect
    from app.native_mcp.service import require_grant_schema
    engine = create_engine("sqlite://")
    try:
        with pytest.raises(RuntimeError, match="grant schema"):
            require_grant_schema(engine)
        assert inspect(engine).get_table_names() == []
    finally:
        engine.dispose()
