"""Resolve the PostgreSQL DATABASE_URL used by the API, scheduler, Alembic and tests.

DataRelay Control runs natively. The configured URL is used unchanged; only
explicit overrides (``TEST_DATABASE_URL`` for tests, ``GDC_HOST_DATABASE_URL``
or ``DEV_DATABASE_URL`` for developer shells) replace it. No hostname is
rewritten.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal

Context = Literal["runtime", "alembic", "pytest", "test"]


@dataclass(frozen=True)
class DatabaseUrlResolution:
    """Outcome of ``resolve_runtime_database_url``."""

    url: str
    source: str


def _explicit_host_database_url() -> str | None:
    for key in ("GDC_HOST_DATABASE_URL", "DEV_DATABASE_URL"):
        raw = os.environ.get(key, "").strip()
        if raw:
            return raw
    return None


def resolve_runtime_database_url(
    raw_url: str | None = None,
    *,
    context: Context = "runtime",
) -> DatabaseUrlResolution:
    """Return the PostgreSQL URL for the current process.

    Priority:
    1. ``TEST_DATABASE_URL`` when *context* is pytest/test.
    2. Explicit ``GDC_HOST_DATABASE_URL`` / ``DEV_DATABASE_URL``.
    3. *raw_url* (or ``DATABASE_URL``) unchanged.
    """

    if context in ("pytest", "test"):
        test_url = os.environ.get("TEST_DATABASE_URL", "").strip()
        if test_url:
            return DatabaseUrlResolution(url=test_url, source="TEST_DATABASE_URL")

    explicit_host = _explicit_host_database_url()
    if explicit_host:
        return DatabaseUrlResolution(url=explicit_host, source="GDC_HOST_DATABASE_URL")

    url = (raw_url or os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        return DatabaseUrlResolution(url="", source="empty")
    return DatabaseUrlResolution(url=url, source="unchanged")


def apply_resolved_database_url_env(
    raw_url: str | None = None,
    *,
    context: Context = "runtime",
) -> DatabaseUrlResolution:
    """Resolve URL and mirror into ``DATABASE_URL`` for subprocesses (Alembic, scripts)."""

    resolution = resolve_runtime_database_url(raw_url, context=context)
    if resolution.url:
        os.environ["DATABASE_URL"] = resolution.url
    return resolution
