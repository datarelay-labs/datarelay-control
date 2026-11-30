"""Connector scoped public CA validation and PostgreSQL connection contract."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import HTTPException

from app.connectors.router import _build_database_query_config_json, _serialize
from app.connectors.models import Connector
from app.sources.models import Source
from app.connectors.schemas import ConnectorUpdate
from app.sources.database_query import tls
from app.runtime.errors import SourceFetchError


def certificate(ca=True):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture-ca")])
    now = datetime.now(timezone.utc)
    return (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
            .sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode("ascii"))


@pytest.mark.parametrize("mode", ["verify-ca", "verify-full"])
def test_scoped_ca_is_used_only_during_connect(monkeypatch, mode):
    ca = certificate()
    paths = []
    def connect(**kwargs):
        assert kwargs["sslmode"] == mode
        path = Path(kwargs["sslrootcert"])
        paths.append(path)
        assert path.read_text() == ca
        assert path.stat().st_mode & 0o777 == 0o600
        return object()
    monkeypatch.setattr(tls.psycopg2, "connect", connect)
    tls.connect_postgres(sslmode=mode, ssl_ca_pem=ca, host="db.example")
    assert len(paths) == 1 and not paths[0].exists()


def test_default_unchanged_and_no_verify_downgrade(monkeypatch):
    seen = []
    monkeypatch.setattr(tls.psycopg2, "connect", lambda **kw: seen.append(kw))
    tls.connect_postgres(sslmode="verify-full")
    tls.connect_postgres(sslmode="require", ssl_ca_pem=certificate())
    assert seen == [{"sslmode": "verify-full"}, {"sslmode": "require"}]
    with pytest.raises(SourceFetchError):
        tls.connect_postgres(sslmode="verify-full", ssl_ca_pem="not a certificate")
    assert len(seen) == 2


def test_ca_validation_rejects_paths_private_keys_and_leaf():
    ca = certificate()
    assert tls.normalize_ca_pem(ca + ca) == ca + ca
    for invalid in ["/etc/ssl/certs/ca-certificates.crt", "-----BEGIN PRIVATE KEY-----",
                    ca + "-----BEGIN PRIVATE KEY-----", certificate(ca=False), "x" * 131073]:
        with pytest.raises(ValueError):
            tls.normalize_ca_pem(invalid)


def test_ca_config_roundtrip_clear_and_reject_invalid():
    ca = certificate()
    existing = {"host": "db.example", "db_type": "POSTGRESQL", "database": "test",
                "username": "reader", "password": "fixture", "ssl_mode": "VERIFY_FULL"}
    token = datetime.now(timezone.utc)
    payload = ConnectorUpdate(ssl_ca_pem=ca, expected_updated_at=token)
    stored = _build_database_query_config_json(payload, existing, partial=True)
    assert stored["ssl_ca_pem"] == ca
    assert _build_database_query_config_json(ConnectorUpdate(name="rename", expected_updated_at=token), stored, partial=True)["ssl_ca_pem"] == ca
    assert "ssl_ca_pem" not in _build_database_query_config_json(ConnectorUpdate(ssl_ca_pem="", expected_updated_at=token), stored, partial=True)
    with pytest.raises(HTTPException) as exc:
        _build_database_query_config_json(ConnectorUpdate(ssl_ca_pem="bad", expected_updated_at=token), stored, partial=True)
    assert exc.value.status_code == 422


def test_certificate_failure_does_not_disclose_host_path():
    assert "/home/" not in tls.safe_connection_error(RuntimeError('root certificate file "/home/service/.postgresql/root.crt" does not exist'))


def test_connector_read_never_returns_arbitrary_pem():
    cert = certificate()
    connector = Connector(id=1, name="fixture", status="STOPPED")
    source = Source(id=1, connector_id=1, source_type="DATABASE_QUERY",
                    config_json={"host": "db.example", "ssl_ca_pem": cert}, auth_json={}, enabled=True)
    assert _serialize(connector, source, 0).ssl_ca_pem == cert
    source.config_json = {"host": "db.example", "ssl_ca_pem": "-----BEGIN PRIVATE KEY-----fixture"}
    assert _serialize(connector, source, 0).ssl_ca_pem == "********"
