"""A certificate regenerated in Settings > HTTPS must not strand the installation (F-1321)."""
import hashlib
import http.server
import json
import ssl
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts/native-install/lib"))

import install_host as host
import install_nginx as nginx
import install_transaction as tx

from app.platform_admin.cert_service import generate_self_signed_certificate


def _generate(directory, *, dns=("localhost",)):
    generate_self_signed_certificate(ip_sans=["192.0.2.10"], dns_sans=list(dns), valid_days=30,
                                     cert_path=directory / "server.crt", key_path=directory / "server.key")


def _recorded(path):
    return {"identity": host.identity(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


@pytest.fixture
def installed(tmp_path, monkeypatch):
    root, state_dir, etc = tmp_path / "root", tmp_path / "state", tmp_path / "etc"
    tls = state_dir / "tls"
    for path in (root, tls, etc):
        path.mkdir(parents=True)
    _generate(tls)
    trust = root / ".install-tls.crt"
    trust.write_bytes((tls / "server.crt").read_bytes())
    h = object.__new__(host.FreshHost)
    h.config = etc / "datarelay-control.env"
    h.config.write_bytes(b"A=1\n")
    h.plan = {"https_port": 1, "server_name": "_"}
    recorded = {"config_identity": host.identity(h.config),
                "config_sha256": hashlib.sha256(b"A=1\n").hexdigest(),
                "tls_server_crt": _recorded(tls / "server.crt"),
                "tls_server_key": _recorded(tls / "server.key"), "tls_trust": _recorded(trust)}
    h.read = lambda: json.loads(json.dumps(recorded))
    parents = {path: host.identity(path) for path in (etc, tls)}
    h.verify_directory = lambda path: parents[path]
    monkeypatch.setattr(host, "STATE", state_dir)
    monkeypatch.setattr(host, "ROOT", root)
    monkeypatch.setattr(nginx, "ACTIVE_STATE", tmp_path / "active.json")
    return h, tls, recorded


def test_unchanged_certificate_keeps_the_recorded_evidence(installed):
    h, _, recorded = installed
    assert host.live_tls_state(recorded) is recorded
    assert host.loopback_pins(recorded) is None


def test_regenerated_certificate_is_backed_up_instead_of_refused(installed):
    h, tls, recorded = installed
    before = json.dumps(recorded)
    _generate(tls, dns=("edge.example.invalid",))
    snapshot = h.backup_config_snapshot()
    for name in ("server.crt", "server.key"):
        assert snapshot[str(tls / name).lstrip("/")] == (tls / name).read_bytes()
    assert json.dumps(recorded) == before
    assert len(host.loopback_pins(recorded)) == 2


@pytest.mark.parametrize("case", ["other-key", "garbage", "replaced-file", "mode", "symlink", "empty"])
def test_other_certificate_changes_are_still_refused(installed, tmp_path, case):
    h, tls, recorded = installed
    key = tls / "server.key"
    if case == "other-key":
        other = tmp_path / "other"
        other.mkdir()
        _generate(other)
        key.write_bytes((other / "server.key").read_bytes())
    elif case == "garbage":
        (tls / "server.crt").write_bytes(b"not a certificate")
    elif case == "replaced-file":
        body = key.read_bytes()
        key.rename(tls / "previous.key")
        key.write_bytes(body)
        key.chmod(recorded["tls_server_key"]["identity"]["mode"])
    elif case == "mode":
        key.chmod(0o666)
    elif case == "symlink":
        key.rename(tls / "previous.key")
        key.symlink_to(tls / "previous.key")
    else:
        key.write_bytes(b"")
    with pytest.raises((OSError, tx.RecoveryRequired)):
        h.backup_config_snapshot()


class _Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"status":"ok"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _Quiet(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass


def _serve(directory=None):
    server = _Quiet(("127.0.0.1", 0), _Health)
    if directory is not None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(directory / "server.crt", directory / "server.key")
        server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_health_follows_the_regenerated_certificate_but_no_other(installed, tmp_path):
    h, tls, _ = installed
    # The operator's names need not include the loopback name.
    _generate(tls, dns=("edge.example.invalid",))
    server = _serve(tls)
    try:
        h.plan["https_port"] = server.server_port
        assert h.reinstall_health() is True
    finally:
        server.shutdown()
        server.server_close()
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    _generate(foreign)
    server = _serve(foreign)
    try:
        h.plan["https_port"] = server.server_port
        with pytest.raises(ssl.SSLCertVerificationError):
            h.reinstall_health()
    finally:
        server.shutdown()
        server.server_close()


def test_reinstall_that_adopted_a_regenerated_certificate_stays_healthy(installed):
    # A retained reinstall records the regenerated pair as its own baseline
    # and trusted copy. Its names are still the operator's.
    h, tls, recorded = installed
    _generate(tls, dns=("edge.example.invalid",))
    recorded.update(host.live_tls_state(h.read()))
    trust = host.ROOT / ".install-tls.crt"
    trust.write_bytes((tls / "server.crt").read_bytes())
    recorded["tls_trust"] = _recorded(trust)
    assert host.live_tls_state(recorded) is recorded
    server = _serve(tls)
    try:
        h.plan["https_port"] = server.server_port
        assert h.reinstall_health() is True
    finally:
        server.shutdown()
        server.server_close()


def test_regenerated_but_not_yet_loaded_certificate_is_healthy(installed, tmp_path):
    h, tls, _ = installed
    loaded = tmp_path / "loaded"
    loaded.mkdir()
    for name in ("server.crt", "server.key"):
        (loaded / name).write_bytes((tls / name).read_bytes())
    server = _serve(loaded)
    try:
        h.plan["https_port"] = server.server_port
        assert h.reinstall_health() is True
        _generate(tls)
        assert h.reinstall_health() is True
    finally:
        server.shutdown()
        server.server_close()


def test_credentials_are_never_sent_to_a_regenerated_certificate(installed):
    h, tls, recorded = installed
    _generate(tls)
    with pytest.raises(ValueError):
        nginx.verify_https(port=1, server_name="_", cert=host.ROOT / ".install-tls.crt",
                           password="fixture-only", pins=host.loopback_pins(recorded))


def test_health_uses_http_after_the_operator_turned_https_off(installed, monkeypatch):
    h, _, _ = installed
    server = _serve()
    try:
        value = {"schema_version": 1, "http_port": server.server_port, "https_port": 1, "tls_active": False}
        monkeypatch.setattr(nginx, "_live_listener", lambda: value)
        assert h.reinstall_health() is True
        value["tls_active"] = True
        with pytest.raises(OSError):
            h.reinstall_health()
    finally:
        server.shutdown()
        server.server_close()
