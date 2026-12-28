"""A never-configured HTTPS row follows a native install's live TLS state."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.platform_admin import native_nginx_dispatch, repository


class FakeDb:
    def __init__(self):
        self.commits = 0

    def commit(self):
        self.commits += 1

    def refresh(self, row):
        pass


def row(**changes):
    value = dict(enabled=False, redirect_http_to_https=False, proxy_last_reload_at=None, cert_generated_at=None)
    value.update(changes)
    return SimpleNamespace(**value)


LIVE = {"http_port": 80, "https_port": 443, "tls_enabled": True, "redirect_http_to_https": True, "tls_active": True}


@pytest.mark.parametrize("live,changes,expected", [
    (LIVE, {}, (True, True)),
    ({**LIVE, "redirect_http_to_https": False}, {}, (True, False)),
    (None, {}, (False, False)),
    ({**LIVE, "tls_active": False}, {}, (False, False)),
    (LIVE, {"proxy_last_reload_at": datetime.now(timezone.utc)}, (False, False)),
    (LIVE, {"cert_generated_at": datetime.now(timezone.utc)}, (False, False)),
])
def test_seed_native_https_row(monkeypatch, live, changes, expected):
    monkeypatch.setattr(native_nginx_dispatch, "active_listener_state", lambda: live)
    db, target = FakeDb(), row(**changes)
    repository._seed_native_https_row(db, target)
    assert (target.enabled, target.redirect_http_to_https) == expected
    assert db.commits == (1 if expected[0] else 0)


def test_active_listener_state_rejects_missing_flags(tmp_path, monkeypatch):
    site = tmp_path / "site"
    site.mkdir()
    (tmp_path / "requests").mkdir()
    monkeypatch.setattr(native_nginx_dispatch, "request_directory", lambda: tmp_path / "requests")
    (site / "active.json").write_text('{"http_port": 80, "https_port": 443}')
    # Not root-owned in the test environment, so it is never trusted.
    assert native_nginx_dispatch.active_listener_state() is None
    assert native_nginx_dispatch.active_listener_ports() is None
