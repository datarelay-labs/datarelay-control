"""The installed native single-origin UI shell loads before sign-in.

Native installs proxy ``/`` to the API process, which serves the React shell.
With ``REQUIRE_AUTH`` the shell, assets and browser navigations to client
routes must render the login page, while API and unknown non-browser paths
keep returning ``401 AUTH_REQUIRED``. No product DB or lifespan is touched.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import settings

_API = settings.API_PREFIX.rstrip("/")
_HTML = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from app.main import app

    monkeypatch.setattr(settings, "REQUIRE_AUTH", True)
    return TestClient(app)


@pytest.mark.parametrize("headers", [{}, _HTML])
def test_root_shell_renders_without_token(client: TestClient, headers: dict) -> None:
    res = client.get("/", headers=headers)
    assert res.status_code == 200, res.text
    assert "text/html" in res.headers["content-type"]


def test_browser_navigation_to_client_route_is_not_auth_blocked(client: TestClient) -> None:
    res = client.get("/streams", headers=_HTML)
    # 200 with a built frontend; 404 "UI not built" without one. Never 401.
    assert res.status_code in (200, 404), res.text
    assert res.status_code != 401


@pytest.mark.parametrize("path", ["/streams", "/healthcheck", "/docs-malicious"])
def test_non_browser_unknown_paths_still_require_auth(client: TestClient, path: str) -> None:
    res = client.get(path, headers={"Accept": "*/*"})
    assert res.status_code == 401, res.text
    assert res.json()["detail"]["error_code"] == "AUTH_REQUIRED"


@pytest.mark.parametrize("path", [f"{_API}/streams", f"{_API}/streams/", f"{_API}/auth/whoami",
                                  f"{_API}/runtime/status", "/api/unknown"])
def test_api_paths_never_borrow_ui_exemption(client: TestClient, path: str) -> None:
    res = client.get(path, headers=_HTML)
    assert res.status_code == 401, res.text
    assert res.json()["detail"]["error_code"] == "AUTH_REQUIRED"


@pytest.mark.parametrize("method", ["post", "put", "delete", "patch"])
def test_ui_shell_exemption_is_read_only(client: TestClient, method: str) -> None:
    res = getattr(client, method)("/", headers=_HTML)
    assert res.status_code == 401, res.text
