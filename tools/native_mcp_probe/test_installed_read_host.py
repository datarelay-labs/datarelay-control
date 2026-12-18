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


def write_frontend_fixture(path):
    (path / "index.html").write_text("<html>product fixture</html>")
    (path / "mcp-consent.html").write_text("<html>built consent</html>")
    (path / "favicon.svg").write_text("<svg/>")
    (path / "assets").mkdir()
    (path / "assets" / "entry.js").write_text("/* public build */")
    (path / "logo").mkdir()
    (path / "logo" / "datarelay-logo.svg").write_text("<svg/>")


def test_same_origin_service_routes_and_disable(tmp_path):
    write_frontend_fixture(tmp_path)
    events, enabled = [], [True]
    product, read = fixture_apps(events)
    host = InstalledReadHost(product=product, read_host=read, issuer=ISSUER,
                             enabled=lambda: enabled[0], frontend_dist=tmp_path)
    with TestClient(host, base_url=ISSUER) as client:
        for path in ("/api/v1/auth/login", "/health", "/streams"):
            assert client.get(path).text == "product:" + path
        assert client.get("/").text == "<html>product fixture</html>"
        assert client.get("/assets/entry.js").text == "/* public build */"
        assert client.head("/assets/entry.js").status_code == 200
        assert client.post("/assets/entry.js").status_code == 405
        assert client.get("/assets/missing.js").status_code == 404
        assert client.get("/logo/datarelay-logo.svg").status_code == 200
        assert client.get("/favicon.svg").status_code == 200
        # A symlink outside the deployment-owned asset root must not be served.
        (tmp_path / "assets" / "outside.js").symlink_to(tmp_path / "index.html")
        assert client.get("/assets/outside.js").status_code == 404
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
        assert client.get("/assets/entry.js").status_code == 200
        assert client.get("/").status_code == 200
    assert events == ["product-start", "mcp-start", "mcp-stop", "product-stop"]


def test_missing_consent_or_unknown_protocol_fails_closed(tmp_path):
    product, read = fixture_apps([])
    with pytest.raises(ValueError, match="built consent"):
        InstalledReadHost(product=product, read_host=read, issuer=ISSUER,
                          enabled=lambda: True, frontend_dist=tmp_path)
    (tmp_path / "mcp-consent.html").write_text("fixture")
    with pytest.raises(ValueError, match="built product frontend assets"):
        InstalledReadHost(product=product, read_host=read, issuer=ISSUER,
                          enabled=lambda: True, frontend_dist=tmp_path)
    write_frontend_fixture(tmp_path)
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



def test_native_api_dropin_replaces_only_existing_api_entry():
    from pathlib import Path
    import shlex

    root = Path(__file__).resolve().parents[2]
    path = root / "packaging/native/mcp/datarelay-control-api.service.d/50-native-mcp.conf"
    lines = [line for line in path.read_text().splitlines() if line and not line.startswith("#")]
    assert lines[:3] == [
        "[Service]",
        "Environment=CONTROL_MCP_INSTALL_CONFIG=/etc/datarelay-control/native-mcp.json",
        "ExecStart=",
    ]
    assert len(lines) == 4 and lines[3].startswith("ExecStart=")
    assert shlex.split(lines[3].split("=", 1)[1]) == [
        "/opt/datarelay-control/current/venv/bin/uvicorn",
        "app.native_mcp.service:create_app",
        "--factory", "--host", "127.0.0.1",
        "--port", "${GDC_UPSTREAM_API_PORT}", "--workers", "${GDC_UVICORN_WORKERS}",
        "--no-proxy-headers",
    ]


@pytest.mark.parametrize("case", ["ready", "issuer", "auth", "database", "missing-consent"])
def test_candidate_admission_reuses_exact_config_parser(tmp_path, monkeypatch, case):
    import json
    from types import SimpleNamespace
    from sqlalchemy.engine import make_url
    from app.native_mcp import install_admission
    from app.config import settings
    from app import database
    app_path = tmp_path / "app/native_mcp/install_admission.py"
    monkeypatch.setattr(install_admission, "__file__", str(app_path))
    frontend = tmp_path / "frontend/dist"
    frontend.mkdir(parents=True)
    if case != "missing-consent":
        (frontend / "mcp-consent.html").write_text("fixture")
    url = "postgresql://fixture:password@127.0.0.1:55433/fixture"
    monkeypatch.setattr(settings, "DATABASE_URL", url)
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "REQUIRE_AUTH", case != "auth")
    monkeypatch.setattr(settings, "AUTH_DEV_HEADER_TRUST", False)
    monkeypatch.setattr(database, "engine", SimpleNamespace(url=make_url(
        url if case != "database" else url.replace("55433", "55434"))))
    seen = []
    def read(engine, **kw):
        seen.append(kw)
        return {**kw, "database_oid": 1, "server_version": 160016, "schema_version": 1}
    monkeypatch.setattr(install_admission, "check_installation", read)
    raw = json.dumps(install_values()).encode()
    args = dict(issuer=ISSUER if case != "issuer" else ISSUER+":18443",
                catalog="fixture", role="fixture", revision="fixture_head")
    if case == "ready":
        result = install_admission.check(raw, **args)
        assert result["issuer"] == ISSUER
        assert seen == [dict(catalog="fixture", role="fixture", revision="fixture_head")]
    else:
        with pytest.raises(ValueError):
            install_admission.check(raw, **args)
        assert not seen
