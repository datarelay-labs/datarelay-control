"""DATABASE_URL resolution for the native API, scheduler, Alembic and tests."""

from __future__ import annotations

import os

import pytest

from app import database_url_resolution
from app.database_url_resolution import (
    apply_resolved_database_url_env,
    resolve_runtime_database_url,
)

NATIVE_URL = "postgresql://gdc:gdc@127.0.0.1:5432/gdc"
HOST_URL = "postgresql://gdc:gdc@127.0.0.1:55432/gdc"


@pytest.fixture(autouse=True)
def _clear_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("TEST_DATABASE_URL", "GDC_HOST_DATABASE_URL", "DEV_DATABASE_URL"):
        monkeypatch.delenv(key, raising=False)


def test_configured_url_is_used_unchanged() -> None:
    res = resolve_runtime_database_url(NATIVE_URL, context="alembic")
    assert res.url == NATIVE_URL
    assert res.source == "unchanged"


@pytest.mark.parametrize("url", [
    "postgresql://gdc:gdc@db.internal.example:5432/gdc",
    "postgresql://gdc:gdc@postgres:5432/gdc",
])
def test_hostnames_are_never_rewritten(url: str) -> None:
    for context in ("runtime", "alembic"):
        res = resolve_runtime_database_url(url, context=context)
        assert res.url == url
        assert res.source == "unchanged"


def test_explicit_host_url_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GDC_HOST_DATABASE_URL", HOST_URL)
    res = resolve_runtime_database_url(NATIVE_URL, context="alembic")
    assert res.url == HOST_URL
    assert res.source == "GDC_HOST_DATABASE_URL"


def test_dev_database_url_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEV_DATABASE_URL", HOST_URL)
    res = resolve_runtime_database_url(NATIVE_URL, context="runtime")
    assert res.url == HOST_URL


def test_pytest_context_prefers_test_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql://gdc:gdc@127.0.0.1:55441/gdc_pytest")
    res = resolve_runtime_database_url(NATIVE_URL, context="pytest")
    assert "55441" in res.url
    assert res.source == "TEST_DATABASE_URL"


def test_empty_url_reports_empty_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    res = resolve_runtime_database_url("", context="runtime")
    assert res.url == ""
    assert res.source == "empty"


def test_resolution_has_no_host_rewrite_fields() -> None:
    res = resolve_runtime_database_url(NATIVE_URL)
    assert set(vars(res)) == {"url", "source"}
    assert not hasattr(database_url_resolution, "hostname_resolves")


def test_apply_resolved_database_url_env_mirrors_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://placeholder@127.0.0.1:1/x")
    res = apply_resolved_database_url_env(NATIVE_URL)
    assert res.url == NATIVE_URL
    assert os.environ["DATABASE_URL"] == NATIVE_URL
