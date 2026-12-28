"""Root-side native nginx apply helper against a private fixture tree.

The helper's root ownership checks are parameterized by ``root_uid``; the
fixture uses the test user's uid. nginx and systemctl are fakes.
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from app.platform_admin import native_nginx_helper as helper
from app.platform_admin.native_nginx_apply import decode_result, new_request, publish_request, read_request_at

ENV = (
    "DATABASE_URL=postgresql://u:p@127.0.0.1:55433/drc\n"
    "GDC_UPSTREAM_API_PORT=18000\n"
    "GDC_TLS_CERT_PATH=/x/server.crt\n"
    "GDC_TLS_KEY_PATH=/x/server.key\n"
    "GDC_HTTP_PORT=18080\n"
    "GDC_HTTPS_PORT=18443\n"
    "SECRET_KEY=keep-me\n"
)
ORIGINAL_SITE = b"# original site\n"


class FakeHost:
    def __init__(self, *, test_codes=(0,), test_output="", reload_ok=True):
        self.test_codes = list(test_codes)
        self.test_output = test_output
        self.reload_ok = reload_ok
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[-1] == "-t":
            code = self.test_codes.pop(0) if len(self.test_codes) > 1 else self.test_codes[0]
            return subprocess.CompletedProcess(argv, code, "", self.test_output if code else "syntax is ok")
        return subprocess.CompletedProcess(argv, 0 if self.reload_ok else 1, "", "")


@pytest.fixture()
def tree(tmp_path):
    queue = tmp_path / "etc/nginx-apply"
    for name in ("requests", "staging", "results", "journal", "site"):
        (queue / name).mkdir(parents=True)
    (queue / "journal").chmod(0o700)
    env = tmp_path / "etc" / "datarelay-control.env"
    env.write_text(ENV)
    env.chmod(0o640)
    root = tmp_path / "opt"
    root.mkdir()
    lock = root / ".install.lock"
    lock.touch()
    lock.chmod(0o600)
    (root / ".install-host.json").write_text(json.dumps({"install_plan": {"server_name": "drc.example"}}))
    (root / ".install-host.json").chmod(0o600)
    paths = helper.HelperPaths(queue=queue, env_file=env, install_root=root, root_uid=os.getuid())
    paths.site.write_bytes(ORIGINAL_SITE)
    paths.site.chmod(0o644)
    paths.active.write_bytes(helper.encode_active(http_port=18080, https_port=18443, tls_enabled=True,
                                                  redirect=True, site=ORIGINAL_SITE, request_id=None))
    paths.active.chmod(0o644)
    return paths


def _publish(paths, **overrides):
    values = dict(tls_enabled=True, redirect_http_to_https=True, http_port=28080, https_port=28443)
    values.update(overrides)
    request = new_request(api_port=18000, postgres_port=55433, **values)
    publish_request(paths.requests, request, api_port=18000, postgres_port=55433)
    return request.request_id


def _run(paths, fake, owners=lambda port: {"nginx"}):
    return helper.process_queue(paths, service_uid=os.getuid(), run=fake, owners=owners, lock_wait=0)


def _result(paths, rid):
    return decode_result((paths.results / f"{rid}.json").read_bytes())


def _active(paths):
    return helper.active_state(paths.active.read_bytes())


def test_apply_success_updates_helper_files_only_and_reloads(tree):
    original_active = tree.active.read_bytes()
    rid = _publish(tree)
    fake = FakeHost()
    assert _run(tree, fake) == [(rid, "applied")]
    result = _result(tree, rid)
    assert result.status == "applied" and result.tls_active is True
    site = tree.site.read_text()
    assert "listen 28443" in site and "drc.example" in site and "/x/server.crt" in site
    active = _active(tree)
    assert (active["http_port"], active["https_port"], active["tls_active"], active["request_id"]) == (
        28080, 28443, True, rid)
    assert active["site_sha256"] == helper._sha(tree.site.read_bytes())
    assert tree.active.read_bytes() != original_active
    # The installer-owned env file is never written by a runtime apply.
    assert tree.env_file.read_text() == ENV
    assert ["/usr/bin/systemctl", "reload", "nginx"] in fake.calls
    assert list(tree.requests.iterdir()) == []
    assert not (tree.journal / "inflight.json").exists()


def test_general_nginx_failure_restores_everything(tree):
    original_active = tree.active.read_bytes()
    rid = _publish(tree)
    _run(tree, FakeHost(test_codes=(1, 0), test_output="unknown directive"))
    result = _result(tree, rid)
    assert result.status == "failed" and result.tls_active is False
    assert tree.site.read_bytes() == ORIGINAL_SITE
    assert tree.active.read_bytes() == original_active
    assert list(tree.requests.iterdir()) == []


def test_certificate_failure_falls_back_to_http_only(tree):
    rid = _publish(tree)
    _run(tree, FakeHost(test_codes=(1, 0), test_output='cannot load certificate "/x/server.crt"'))
    result = _result(tree, rid)
    assert result.status == "applied" and result.tls_active is False
    assert "ssl_certificate" not in tree.site.read_text()
    assert _active(tree)["tls_active"] is False


def test_reload_failure_rolls_back_and_recovers(tree):
    original_active = tree.active.read_bytes()
    rid = _publish(tree)
    with pytest.raises(helper.RecoveryRequired):
        _run(tree, FakeHost(reload_ok=False))
    # The restored state did not reload either: the journal stays for recovery.
    assert (tree.journal / "inflight.json").exists()
    assert tree.site.read_bytes() == ORIGINAL_SITE and tree.active.read_bytes() == original_active
    assert _run(tree, FakeHost()) == [(rid, "failed")]
    assert _result(tree, rid).status == "failed"
    assert not (tree.journal / "inflight.json").exists()


def test_interrupted_apply_is_recovered_before_new_requests(tree):
    original_active = tree.active.read_bytes()
    rid = _publish(tree)
    adapter = helper.HostAdapter(tree, run=FakeHost(), owners=lambda port: {"nginx"})
    context = helper.load_context(tree)
    fd = os.open(tree.requests, os.O_RDONLY | os.O_DIRECTORY)
    try:
        request = read_request_at(fd, f"{rid}.json", service_uid=os.getuid(), api_port=18000, postgres_port=55433)
    finally:
        os.close(fd)
    adapter.preflight(request, context)
    adapter.backup()
    adapter.install_config("# half applied\n")
    adapter.persist_ports(28080, 28443)
    assert tree.active.read_bytes() != original_active
    # Process dies here. Next run must restore before anything else.
    second = _publish(tree, http_port=38080, https_port=38443)
    processed = _run(tree, FakeHost())
    assert processed[0] == (rid, "failed")
    assert processed[1] == (second, "applied")
    assert _active(tree)["http_port"] == 38080


def test_invalid_and_symlinked_requests_are_discarded(tree):
    bad = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
    (tree.requests / f"{bad}.json").write_text("{not json")
    (tree.requests / f"{bad}.json").chmod(0o600)
    target = tree.queue / "outside.json"
    target.write_text("{}")
    link = "6fa459ea-ee8a-4ca4-894e-db77e160355e"
    os.symlink(target, tree.requests / f"{link}.json")
    _run(tree, FakeHost())
    assert _result(tree, bad).status == "failed"
    assert _result(tree, link).status == "failed"
    assert target.exists() and list(tree.requests.iterdir()) == []
    assert tree.site.read_bytes() == ORIGINAL_SITE


def test_foreign_listener_refuses_without_changes(tree):
    rid = _publish(tree)
    fake = FakeHost()
    _run(tree, fake, owners=lambda port: {"docker-proxy"} if port == 28443 else {"nginx"})
    result = _result(tree, rid)
    assert result.status == "failed" and "in use" in result.message
    assert tree.site.read_bytes() == ORIGINAL_SITE
    assert fake.calls == []


def test_busy_lifecycle_lock_reports_failure(tree):
    import fcntl
    rid = _publish(tree)
    fd = os.open(tree.install_root / ".install.lock", os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _run(tree, FakeHost())
    finally:
        os.close(fd)
    assert "lifecycle" in _result(tree, rid).message
    assert tree.site.read_bytes() == ORIGINAL_SITE


def test_active_state_rejects_unknown_or_invalid_fields():
    good = json.loads(helper.encode_active(http_port=1, https_port=2, tls_enabled=False, redirect=False,
                                           site=b"", request_id=None))
    for broken in ({**good, "extra": 1}, {**good, "http_port": 0}, {**good, "tls_active": "yes"}):
        with pytest.raises(helper.RecoveryRequired):
            helper.active_state(json.dumps(broken).encode())


def test_main_refuses_unknown_command_and_non_root(monkeypatch):
    assert helper.main(["other"]) == 2
    monkeypatch.setattr(helper.os, "geteuid", lambda: 1000)
    assert helper.main(["apply"]) == 3


def test_reload_that_does_not_move_listeners_is_rolled_back(tree, monkeypatch):
    # systemctl reload succeeds, but nginx keeps the old listeners (for
    # example a port it cannot bind). The apply must fail and restore.
    monkeypatch.setattr(helper, "RELOAD_SETTLE_SECONDS", 0.3)
    original_site, original_active = tree.site.read_bytes(), tree.active.read_bytes()
    rid = _publish(tree)
    fake = FakeHost()
    _run(tree, fake, owners=lambda port: {"nginx"} if port in (18080, 18443) else set())
    result = json.loads((tree.results / f"{rid}.json").read_text())
    assert result["status"] == "failed"
    assert tree.site.read_bytes() == original_site and tree.active.read_bytes() == original_active
    assert not (tree.journal / "inflight.json").exists()


@pytest.mark.parametrize("case", ["operator-off", "invalid-certificate"])
def test_http_only_site_does_not_wait_for_the_closed_https_port(tree, monkeypatch, case):
    # F-1322: nginx closes the HTTPS port when no TLS server block is left.
    # Requiring that port rolled back every request to turn HTTPS off, and
    # every HTTP-only fallback after a certificate failure.
    monkeypatch.setattr(helper, "RELOAD_SETTLE_SECONDS", 0.3)
    if case == "operator-off":
        rid, fake = _publish(tree, tls_enabled=False, redirect_http_to_https=False), FakeHost()
    else:
        rid = _publish(tree)
        fake = FakeHost(test_codes=(1, 0), test_output='cannot load certificate "/x/server.crt"')
    _run(tree, fake, owners=lambda port: {"nginx"} if port == 28080 else set())
    result = _result(tree, rid)
    assert (result.status, result.tls_active) == ("applied", False)
    active = _active(tree)
    assert (active["http_port"], active["tls_active"]) == (28080, False)
    assert "listen 28443" not in tree.site.read_text()
