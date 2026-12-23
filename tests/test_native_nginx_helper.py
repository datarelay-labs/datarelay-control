"""Root-side native nginx apply helper against a private fixture tree.

The helper's root ownership checks are parameterized by ``root_uid``; the
fixture uses the test user's uid. nginx and systemctl are fakes.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest

from app.platform_admin import native_nginx_helper as helper
from app.platform_admin.native_nginx_apply import decode_result, new_request, publish_request

ENV = (
    "DATABASE_URL=postgresql://u:p@127.0.0.1:55433/drc\n"
    "GDC_UPSTREAM_API_PORT=18000\n"
    "GDC_TLS_CERT_PATH=/x/server.crt\n"
    "GDC_TLS_KEY_PATH=/x/server.key\n"
    "GDC_HTTP_PORT=18080\n"
    "GDC_HTTPS_PORT=18443\n"
    "SECRET_KEY=keep-me\n"
)
ORIGINAL_SITE = "# original site\n"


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
    queue = tmp_path / "var/nginx"
    for name in ("requests", "staging", "results", "journal"):
        (queue / name).mkdir(parents=True)
    (queue / "journal").chmod(0o700)
    etc = tmp_path / "etc"
    etc.mkdir()
    env = etc / "datarelay-control.env"
    env.write_text(ENV)
    env.chmod(0o640)
    site = tmp_path / "conf.d" / "datarelay-control.conf"
    site.parent.mkdir()
    site.write_text(ORIGINAL_SITE)
    site.chmod(0o644)
    root = tmp_path / "opt"
    root.mkdir()
    lock = root / ".install.lock"
    lock.touch()
    lock.chmod(0o600)
    (root / ".install-host.json").write_text(json.dumps({"install_plan": {"server_name": "drc.example"}}))
    (root / ".install-host.json").chmod(0o600)
    return helper.HelperPaths(queue=queue, env_file=env, site=site, install_root=root, root_uid=os.getuid())


def _publish(paths, **overrides):
    values = dict(tls_enabled=True, redirect_http_to_https=True, http_port=28080, https_port=28443)
    values.update(overrides)
    request = new_request(api_port=18000, postgres_port=55433, **values)
    publish_request(paths.requests, request, api_port=18000, postgres_port=55433)
    return request.request_id


def _run(paths, fake, owners=lambda port: set()):
    return helper.process_queue(paths, service_uid=os.getuid(), run=fake, owners=owners, lock_wait=0)


def _result(paths, rid):
    return decode_result((paths.results / f"{rid}.json").read_bytes())


def test_apply_success_updates_site_env_and_reloads(tree):
    rid = _publish(tree)
    fake = FakeHost()
    assert _run(tree, fake) == [(rid, "applied")]
    result = _result(tree, rid)
    assert result.status == "applied" and result.tls_active is True
    site = tree.site.read_text()
    assert "listen 28443" in site and "drc.example" in site and "/x/server.crt" in site
    env = tree.env_file.read_text()
    assert "GDC_HTTP_PORT=28080\n" in env and "GDC_HTTPS_PORT=28443\n" in env
    assert "SECRET_KEY=keep-me" in env and "18080" not in env
    assert oct(tree.env_file.stat().st_mode & 0o777) == oct(0o640)
    assert ["/usr/bin/systemctl", "reload", "nginx"] in fake.calls
    assert list(tree.requests.iterdir()) == []
    assert not (tree.journal / "inflight.json").exists()
    assert list((tree.journal / "env-backups").iterdir())


def test_general_nginx_failure_restores_everything(tree):
    rid = _publish(tree)
    fake = FakeHost(test_codes=(1, 0), test_output="unknown directive")
    _run(tree, fake)
    result = _result(tree, rid)
    assert result.status == "failed" and result.tls_active is False
    assert tree.site.read_text() == ORIGINAL_SITE
    assert tree.env_file.read_text() == ENV
    assert list(tree.requests.iterdir()) == []


def test_certificate_failure_falls_back_to_http_only(tree):
    rid = _publish(tree)
    fake = FakeHost(test_codes=(1, 0), test_output='cannot load certificate "/x/server.crt"')
    _run(tree, fake)
    result = _result(tree, rid)
    assert result.status == "applied" and result.tls_active is False
    assert "ssl_certificate" not in tree.site.read_text()


def test_reload_failure_rolls_back(tree):
    rid = _publish(tree)
    fake = FakeHost(reload_ok=False)
    with pytest.raises(helper.RecoveryRequired):
        _run(tree, fake)
    # The restored state did not reload either: the journal stays for recovery.
    assert (tree.journal / "inflight.json").exists()
    assert tree.site.read_text() == ORIGINAL_SITE and tree.env_file.read_text() == ENV
    # A later run recovers first, then reports the interrupted request as failed.
    assert _run(tree, FakeHost()) == [(rid, "failed")]
    assert _result(tree, rid).status == "failed"
    assert not (tree.journal / "inflight.json").exists()


def test_interrupted_apply_is_recovered_before_new_requests(tree):
    rid = _publish(tree)
    adapter = helper.HostAdapter(tree, run=FakeHost(), owners=lambda port: set())
    context = helper.load_context(tree)
    from app.platform_admin.native_nginx_apply import read_request_at
    fd = os.open(tree.requests, os.O_RDONLY | os.O_DIRECTORY)
    try:
        request = read_request_at(fd, f"{rid}.json", service_uid=os.getuid(), api_port=18000, postgres_port=55433)
    finally:
        os.close(fd)
    adapter.preflight(request, context)
    adapter.backup()
    adapter.install_config("# half applied\n")
    adapter.persist_ports(28080, 28443)
    # Process dies here. Next run must restore before anything else.
    second = _publish(tree, http_port=38080, https_port=38443)
    processed = _run(tree, FakeHost())
    assert processed[0] == (rid, "failed")
    assert processed[1] == (second, "applied")
    assert "GDC_HTTP_PORT=38080" in tree.env_file.read_text()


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
    assert tree.site.read_text() == ORIGINAL_SITE


def test_foreign_listener_refuses_without_changes(tree):
    rid = _publish(tree)
    fake = FakeHost()
    _run(tree, fake, owners=lambda port: {"docker-proxy"} if port == 28443 else {"nginx"})
    result = _result(tree, rid)
    assert result.status == "failed" and "in use" in result.message
    assert tree.site.read_text() == ORIGINAL_SITE and tree.env_file.read_text() == ENV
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
    assert tree.site.read_text() == ORIGINAL_SITE


def test_rewrite_env_ports_appends_missing_keys():
    out = helper.rewrite_env_ports(b"A=1", 1, 2).decode()
    assert out == "A=1\nGDC_HTTP_PORT=1\nGDC_HTTPS_PORT=2\n"


def test_main_refuses_unknown_command_and_non_root(monkeypatch):
    assert helper.main(["other"]) == 2
    monkeypatch.setattr(helper.os, "geteuid", lambda: 1000)
    assert helper.main(["apply"]) == 3
