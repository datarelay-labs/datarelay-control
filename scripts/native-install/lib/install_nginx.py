"""Initial native HTTPS setup using the existing product renderer.

No existing site or TLS key is replaced. The host phase must establish
port admission and hold the installer lock. The conf.d site is a constant
stub including the helper-owned active site; the runtime apply helper is a
separate privilege boundary that only rewrites that active site.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
import stat
import subprocess
import tempfile
from http.client import HTTPConnection, HTTPSConnection

from install_transaction import atomic_json, protected_dir, read_json, sync_dir, RecoveryRequired

SITE = "datarelay-control.conf"
NGINX_DIR = Path("/etc/nginx/conf.d")
TLS_DIR = Path("/var/lib/datarelay-control/tls")
# Runtime apply layout (root-owned ancestors). The installer-owned conf.d
# site is a constant stub that includes the helper-owned active site, so a
# runtime listener change never alters installer receipts.
APPLY_DIR = Path("/etc/datarelay-control/nginx-apply")
ACTIVE_SITE = APPLY_DIR / "site" / "site.conf"
ACTIVE_STATE = APPLY_DIR / "site" / "active.json"


def render_stub():
    return ("# Managed by DataRelay Control. Listener server blocks are in the file below,\n"
            "# which the native nginx apply helper maintains.\n"
            f"include {ACTIVE_SITE};\n")


def active_state_body(*, http, https, site_body):
    """Initial ``active.json``; schema matches the runtime apply helper."""
    site = site_body.encode("utf-8")
    value = {"schema_version": 1, "http_port": http, "https_port": https,
             "tls_enabled": True, "redirect_http_to_https": True,
             "tls_active": b"ssl_certificate " in site,
             "site_sha256": hashlib.sha256(site).hexdigest(), "request_id": None}
    return (json.dumps(value, sort_keys=True) + "\n").encode("utf-8")


def _live_listener():
    """Root-owned live listener state, or None before the helper owns one."""
    try:
        fd = os.open(ACTIVE_STATE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1:
            raise RecoveryRequired("untrusted live listener state")
        data = stream.read(4097)
    value = json.loads(data)
    if not isinstance(value, dict):
        raise RecoveryRequired("invalid live listener state")
    return value


def _listener_port(value, key):
    port = value.get(key)
    if type(port) is not int or not 1 <= port <= 65535:
        raise RecoveryRequired("invalid live listener state")
    return port


def live_https_port(plan):
    """HTTPS port currently served: the helper's live state, else the plan."""
    value = _live_listener()
    return plan["https_port"] if value is None else _listener_port(value, "https_port")


def live_http_only_port():
    """HTTP port when an operator turned the HTTPS listener off, else None."""
    value = _live_listener()
    if value is None or value.get("tls_active") is not False:
        return None
    return _listener_port(value, "http_port")


def tls_pair_matches(cert, key):
    """Whether PEM bytes are one usable certificate and its private key."""
    with tempfile.TemporaryDirectory(prefix="drc-tls-pair-") as directory:
        paths = []
        for name, body in (("cert", cert), ("key", key)):
            path = Path(directory) / name
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(body)
            paths.append(str(path))
        try:
            # An encrypted key must fail here instead of prompting a terminal.
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(*paths, password=lambda: b"")
        except (ssl.SSLError, ValueError):
            return False
    return True


def certificate_der(body):
    """DER of the first (leaf) certificate in PEM bytes."""
    end = "-----END CERTIFICATE-----"
    text = body.decode("ascii")
    start = text.index("-----BEGIN CERTIFICATE-----")
    return ssl.PEM_cert_to_DER_cert(text[start:text.index(end, start) + len(end)])


def generate_material(directory, *, server_name, addresses):
    """Private candidate TLS material; uses the product's cert implementation."""
    from app.platform_admin.cert_service import generate_self_signed_certificate
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import load_pem_private_key, Encoding, PublicFormat
    directory = protected_dir(directory)
    cert, key = directory / "server.crt", directory / "server.key"
    if any(path.exists() or path.is_symlink() for path in (cert, key)):
        raise FileExistsError("existing TLS material")
    ips = {"127.0.0.1", *addresses}
    dns = {"localhost"}
    if server_name != "_":
        try:
            ips.add(str(ipaddress.ip_address(server_name)))
        except ValueError:
            dns.add(server_name)
    ips = sorted({str(ipaddress.ip_address(value)) for value in ips})
    # The existing cert generator writes files directly; use a private
    # directory and restrictive umask for its first write.
    old_umask = os.umask(0o077)
    try:
        generate_self_signed_certificate(ip_sans=ips, dns_sans=sorted(dns), valid_days=365,
                                         cert_path=cert, key_path=key)
    finally:
        os.umask(old_umask)
    cert.chmod(0o644)
    key.chmod(0o600)
    public = x509.load_pem_x509_certificate(cert.read_bytes()).public_key()
    private = load_pem_private_key(key.read_bytes(), password=None)
    if public.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo) != private.public_key().public_bytes(
            Encoding.DER, PublicFormat.SubjectPublicKeyInfo):
        raise RuntimeError("certificate and key do not match")
    for path in (cert, key):
        with path.open("rb") as stream:
            os.fsync(stream.fileno())
    sync_dir(directory)
    return cert, key


def render_site(*, http, https, api, pg, server_name, cert, key, ipv6):
    from app.platform_admin.nginx_runtime import render_native_nginx_site_conf
    return render_native_nginx_site_conf(
        tls_enabled=True, redirect_http_to_https=True, http_port=http, https_port=https,
        api_port=api, postgres_port=pg, server_name=server_name,
        cert_path=str(cert), key_path=str(key), ipv6_enabled=ipv6)


def config_valid(result):
    # nginx can exit 0 while silently ignoring a conflicting server name.
    # Never admit that as a successful shared-listener installation.
    return result.returncode == 0 and "conflicting server name" not in (
        result.stdout + result.stderr).lower()


def publish_site(directory, journal, body):
    directory, journal = protected_dir(directory), protected_dir(journal)
    site = directory / SITE
    receipt = journal / ".install-nginx.json"
    if any(path.exists() or path.is_symlink() for path in (site, receipt)):
        raise FileExistsError("existing nginx site or lifecycle receipt")
    data = body.encode("utf-8")
    fd, name = tempfile.mkstemp(prefix=".datarelay-site-", dir=directory)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            info = os.fstat(stream.fileno())
        atomic_json(receipt, {"schema_version": 1, "inode": info.st_ino, "device": info.st_dev,
                              "sha256": hashlib.sha256(data).hexdigest()})
        os.link(temp, site, follow_symlinks=False)
        temp.unlink()
        sync_dir(directory)
    finally:
        temp.unlink(missing_ok=True)
    return site


def remove_site(directory, journal):
    directory, journal = protected_dir(directory), protected_dir(journal)
    site = directory / SITE
    if not site.exists() and not site.is_symlink():
        return True
    receipt = read_json(journal / ".install-nginx.json")
    fd = os.open(site, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o644 or info.st_nlink != 1
                or (info.st_dev, info.st_ino) != (receipt.get("device"), receipt.get("inode"))):
            raise RecoveryRequired("nginx site ownership not confirmed")
        body = stream.read(262145)
    if len(body) > 262144 or hashlib.sha256(body).hexdigest() != receipt.get("sha256"):
        raise RecoveryRequired("nginx site changed; preserve it")
    site.unlink()
    sync_dir(directory)
    return True


def local_https_connection(*, port, server_name, cert, pins=None):
    """Pinned loopback transport shared by native health/profile probes.

    ``pins`` (DER certificates) replaces name and chain verification after an
    operator regenerated the certificate: its names are the operator's choice,
    so the listener must present exactly one of those certificates instead.
    """
    import socket
    host = "localhost" if server_name == "_" else server_name
    if pins is None:
        context = ssl.create_default_context(cafile=str(cert))
    else:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    class LocalConnection(HTTPSConnection):
        def connect(self):
            raw = socket.create_connection(("127.0.0.1", self.port), timeout=10)
            try:
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
                if pins is not None and self.sock.getpeercert(binary_form=True) not in pins:
                    raise ssl.SSLCertVerificationError("listener certificate is not the installed one")
            except BaseException:
                raw.close()
                raise
    return host, lambda: LocalConnection(host, port, context=context, timeout=10)


def verify_profile_https(*, port, server_name, cert, issuer, enabled, pins=None):
    """Observe public read-only OAuth metadata on the exact TLS authority.

    The disabled product may return its SPA fallback, but must not expose
    OAuth metadata or an unexpected response. No client enrollment or
    token exchange is performed.
    """
    if type(enabled) is not bool or server_name == "_":
        raise ValueError("explicit MCP HTTPS authority required")
    expected = "https://" + server_name + (":" + str(port) if port != 443 else "")
    if issuer != expected or not verify_https(
            port=port, server_name=server_name, cert=cert, password=None, pins=pins):
        return False
    _, connect = local_https_connection(port=port, server_name=server_name, cert=cert, pins=pins)
    for path in ("/.well-known/oauth-authorization-server", "/.well-known/oauth-protected-resource/mcp"):
        connection = connect()
        try:
            connection.request("GET", path, headers={"Host": issuer.removeprefix("https://")})
            response = connection.getresponse()
            body = response.read(1048577)
            content_type = response.getheader("Content-Type", "").split(";", 1)[0].lower()
            if len(body) > 1048576:
                return False
            if not enabled:
                if response.status != 404 and not (response.status == 200 and content_type == "text/html"):
                    return False
                continue
            if response.status != 200 or content_type != "application/json":
                return False
            value = json.loads(body)
            if not isinstance(value, dict):
                return False
            if path.endswith("authorization-server"):
                if (value.get("issuer") != issuer or value.get("authorization_endpoint") != issuer + "/authorize"
                        or value.get("token_endpoint") != issuer + "/token"
                        or value.get("registration_endpoint") is not None):
                    return False
            elif value.get("resource") != issuer + "/mcp" or value.get("authorization_servers") != [issuer]:
                return False
        finally:
            connection.close()
    return True


def verify_http_only(*, port):
    """Loopback health of a listener whose operator turned HTTPS off."""
    for path in ("/health/live", "/health/ready"):
        connection = HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.request("GET", path)
            result = connection.getresponse()
            data = result.read(1048577)
            if result.status != 200 or len(data) > 1048576 or json.loads(data).get("status") != "ok":
                return False
        finally:
            connection.close()
    return True


def verify_https(*, port, server_name, cert, password, pins=None):
    """Real HTTPS health and login through loopback with certificate verification.

    Use the configured name for HTTP Host and TLS SNI, but connect only to
    loopback. Never follow redirects or expose credentials in argv/logs.
    """
    if password is not None and pins is not None:
        raise ValueError("credentials require the protected certificate")
    host, connect = local_https_connection(port=port, server_name=server_name, cert=cert, pins=pins)
    paths = ("/health/live", "/health/ready")
    if password is not None:
        paths += ("/api/v1/auth/login",)
    for path in paths:
        connection = connect()
        try:
            if path.endswith("/login"):
                connection.request("POST", path,
                                   body=json.dumps({"username": "admin", "password": password}),
                                   headers={"Content-Type": "application/json"})
            else:
                connection.request("GET", path)
            result = connection.getresponse()
            data = result.read(1048577)
            if result.status != 200 or len(data) > 1048576:
                return False
            if not path.endswith("/login") and json.loads(data).get("status") != "ok":
                return False
        finally:
            connection.close()
    return True


def apply_initial(directory, journal, body, *, test, reload):
    """Publish the initial product site; reject warnings and restore on failure."""
    publish_site(directory, journal, body)
    if config_valid(test()) and reload() is True:
        return True
    remove_site(directory, journal)
    if not config_valid(test()) or reload() is not True:
        raise RecoveryRequired("prior nginx configuration not restored")
    return False
