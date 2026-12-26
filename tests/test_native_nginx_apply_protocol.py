"""Strict native request admission and publication, using only private files."""
import json
import os
from pathlib import Path
import uuid

import pytest

from app.platform_admin.native_nginx_apply import (
    ApplyResult, ProtocolError, decode_request, decode_result, new_request,
    publish_request, read_request_at,
)

PORTS = dict(api_port=18000, postgres_port=55433)


def request():
    return new_request(tls_enabled=True, redirect_http_to_https=True,
                       http_port=18080, https_port=18443, **PORTS)


def test_request_roundtrip():
    value = request()
    assert decode_request(value.encode(), **PORTS, expected_id=value.request_id) == value
    assert uuid.UUID(value.request_id).version == 4


@pytest.mark.parametrize("changes", [
    {"request_id": "../escape"}, {"action": "reload"},
    {"tls_enabled": 1}, {"redirect_http_to_https": "true"},
    {"http_port": True}, {"http_port": "18080"}, {"http_port": 0},
    {"http_port": 65536}, {"http_port": 5432}, {"http_port": 18000},
    {"https_port": 55433}, {"https_port": 18080}, {"tls_enabled": False},
    {"command": "not-allowed"}, {"cert_path": "/tmp/not-allowed"},
])
def test_bad_requests(changes):
    raw = json.loads(request().encode())
    raw.update(changes)
    with pytest.raises(ProtocolError):
        decode_request(json.dumps(raw).encode(), **PORTS)


@pytest.mark.parametrize("raw", [b"", b"x"*4097, b"[]", b"null", b"\xff", b'{"action":"apply","action":"apply"}'])
def test_bad_wire(raw):
    with pytest.raises(ProtocolError):
        decode_request(raw, **PORTS)


def test_missing_field_and_filename_mismatch():
    value = request()
    obj = json.loads(value.encode())
    del obj["https_port"]
    with pytest.raises(ProtocolError):
        decode_request(json.dumps(obj).encode(), **PORTS)
    with pytest.raises(ProtocolError):
        decode_request(value.encode(), **PORTS, expected_id=str(uuid.uuid4()))


def test_atomic_no_clobber_publication(tmp_path):
    requests = tmp_path / "requests"
    requests.mkdir()
    (tmp_path / "staging").mkdir()
    value = request()
    path = publish_request(requests, value, **PORTS)
    assert path.read_bytes() == value.encode()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.stat().st_nlink == 1
    with pytest.raises(FileExistsError):
        publish_request(requests, value, **PORTS)
    assert list((tmp_path / "staging").iterdir()) == []
    fd = os.open(requests, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert read_request_at(fd, path.name, service_uid=os.getuid(), **PORTS) == value
    finally:
        os.close(fd)


@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory", "hardlink", "oversize", "mode", "owner", "wrong_id"])
def test_unsafe_file_rejected(tmp_path, kind):
    value = request()
    path = tmp_path / (value.request_id + ".json")
    service_uid = os.getuid()
    if kind == "symlink":
        original = tmp_path / "target"
        original.write_bytes(value.encode())
        path.symlink_to(original)
    elif kind == "fifo":
        os.mkfifo(path, mode=0o600)
    elif kind == "directory":
        path.mkdir()
    else:
        path.write_bytes(request().encode() if kind == "wrong_id" else value.encode())
        path.chmod(0o600)
        if kind == "hardlink":
            os.link(path, tmp_path / "link")
        elif kind == "oversize":
            path.write_bytes(b"x"*4097)
        elif kind == "mode":
            path.chmod(0o644)
        elif kind == "owner":
            service_uid += 1
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises((OSError, ProtocolError)):
            read_request_at(fd, path.name, service_uid=service_uid, **PORTS)
    finally:
        os.close(fd)


def test_result_bounded_utf8_and_strict_schema():
    value = ApplyResult("applied", True, "한"*200, "한"*2000)
    parsed = decode_result(value.encode())
    assert parsed.status == "applied" and parsed.tls_active
    assert len(parsed.message.encode()) <= 512
    assert len(parsed.nginx_test_output.encode()) <= 4096
    for raw in (b'{}', b'[]', b'x'*32769, b'{"status":"applied","tls_active":1,"message":"","nginx_test_output":""}'):
        with pytest.raises(ProtocolError):
            decode_result(raw)


class FixtureHost:
    """File-backed transaction adapter; never touches host nginx or services."""
    def __init__(self, root, *, failures=(), checks=()):
        from app.platform_admin.native_nginx_transaction import ConfigCheck
        self.conf = root / "site.conf"
        self.env = root / "native.env"
        self.conf.write_text("original nginx config")
        self.env.write_text("# operator configuration\nGDC_HTTP_PORT=19080\nGDC_HTTPS_PORT=19443\n")
        self.events = []
        self.failures = list(failures)
        self.checks = list(checks)
        self.good = ConfigCheck(True)
        self.original = self.conf.read_bytes(), self.env.read_bytes()
        self.backup_path = root / "backup"

    def step(self, name):
        self.events.append(name)
        if self.failures and self.failures[0] == name:
            self.failures.pop(0)
            raise OSError("fixture failure")

    def preflight(self, request, context):
        self.step("preflight")

    def backup(self):
        self.step("backup")
        self.backup_path.mkdir()
        (self.backup_path / "site.conf").write_bytes(self.conf.read_bytes())
        (self.backup_path / "native.env").write_bytes(self.env.read_bytes())
        return self.backup_path

    def install_config(self, body):
        self.step("install")
        self.conf.write_text(body)

    def test_config(self):
        self.step("test")
        return self.checks.pop(0) if self.checks else self.good

    def persist_ports(self, http_port, https_port):
        # Mutate before the injected failure to exercise partial writes.
        self.env.write_text(f"GDC_HTTP_PORT={http_port}\nGDC_HTTPS_PORT={https_port}\n")
        self.step("persist")

    def reload(self):
        self.step("reload")
        return True

    def restore(self, backup):
        self.step("restore")
        self.conf.write_bytes((backup / "site.conf").read_bytes())
        self.env.write_bytes((backup / "native.env").read_bytes())


def context():
    from app.platform_admin.native_nginx_transaction import NativeRenderContext
    return NativeRenderContext(api_port=18000, postgres_port=55433,
        server_name="control.example.invalid", cert_path="/var/lib/datarelay-control/tls/server.crt",
        key_path="/var/lib/datarelay-control/tls/server.key", ipv6_enabled=False)


def test_transaction_success_order(tmp_path):
    from app.platform_admin.native_nginx_transaction import apply_transaction
    host = FixtureHost(tmp_path)
    result = apply_transaction(request(), context(), host)
    assert result.status == "applied" and result.tls_active
    assert host.events == ["preflight", "backup", "install", "test", "persist", "reload"]
    assert "listen 18443 ssl;" in host.conf.read_text()
    assert "GDC_HTTPS_PORT=18443" in host.env.read_text()


def test_certificate_specific_fallback_only(tmp_path):
    from app.platform_admin.native_nginx_transaction import ConfigCheck, apply_transaction
    host = FixtureHost(tmp_path, checks=[ConfigCheck(False, True), ConfigCheck(True)])
    result = apply_transaction(request(), context(), host)
    assert result.status == "applied" and not result.tls_active
    assert "fallback" in result.message
    assert host.events.count("install") == 2
    assert "ssl_certificate" not in host.conf.read_text()
    assert "return 308" not in host.conf.read_text()


def test_non_certificate_failure_restores_without_fallback(tmp_path):
    from app.platform_admin.native_nginx_transaction import ConfigCheck, apply_transaction
    host = FixtureHost(tmp_path, checks=[ConfigCheck(False, False), ConfigCheck(True)])
    result = apply_transaction(request(), context(), host)
    assert result.status == "failed"
    assert host.events.count("install") == 1
    assert host.events[-3:] == ["restore", "test", "reload"]
    assert (host.conf.read_bytes(), host.env.read_bytes()) == host.original


@pytest.mark.parametrize("point", ["preflight", "backup", "install", "test", "persist", "reload"])
def test_transaction_failure_restores_exact_bytes(tmp_path, point):
    from app.platform_admin.native_nginx_transaction import apply_transaction
    host = FixtureHost(tmp_path, failures=[point])
    result = apply_transaction(request(), context(), host)
    assert result.status == "failed"
    assert (host.conf.read_bytes(), host.env.read_bytes()) == host.original
    if point in ("preflight", "backup"):
        assert "install" not in host.events and "reload" not in host.events
    else:
        assert host.events[-3:] == ["restore", "test", "reload"]


def test_failed_tls_fallback_restores_previous(tmp_path):
    from app.platform_admin.native_nginx_transaction import ConfigCheck, apply_transaction
    host = FixtureHost(tmp_path, checks=[ConfigCheck(False, True), ConfigCheck(False), ConfigCheck(True)])
    assert apply_transaction(request(), context(), host).status == "failed"
    assert (host.conf.read_bytes(), host.env.read_bytes()) == host.original


@pytest.mark.parametrize("failures", [("persist", "restore"), ("persist", "reload"), ("persist", "test")])
def test_rollback_failure_requires_recovery(tmp_path, failures):
    from app.platform_admin.native_nginx_transaction import RecoveryRequired, apply_transaction
    host = FixtureHost(tmp_path, failures=failures)
    with pytest.raises(RecoveryRequired):
        apply_transaction(request(), context(), host)
