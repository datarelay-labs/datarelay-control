"""Connector-scoped PostgreSQL CA verification, without modifying host trust."""

from __future__ import annotations

import re
from tempfile import NamedTemporaryFile
from typing import Any

import psycopg2
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from app.runtime.errors import SourceFetchError

_MAX_CA_BYTES = 128 * 1024
_CERTIFICATE = re.compile(r"-----BEGIN CERTIFICATE-----[\s\S]*?-----END CERTIFICATE-----")


def normalize_ca_pem(value: Any) -> str:
    """Accept only bounded public CA certificates; reject paths and private keys."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw.encode("utf-8")) > _MAX_CA_BYTES:
        raise ValueError("CA certificate bundle exceeds 128 KiB")
    blocks = _CERTIFICATE.findall(raw)
    if not blocks or _CERTIFICATE.sub("", raw).strip():
        raise ValueError("Provide a PEM bundle containing only CA certificates")
    normalized = []
    for block in blocks:
        try:
            cert = x509.load_pem_x509_certificate(block.encode("ascii"))
            constraints = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
            if not constraints.ca:
                raise ValueError("not a CA")
        except (ValueError, UnicodeError, x509.ExtensionNotFound) as exc:
            raise ValueError("Every PEM certificate must be a valid CA certificate") from exc
        normalized.append(cert.public_bytes(serialization.Encoding.PEM).decode("ascii"))
    return "".join(normalized)


def connect_postgres(*, ssl_ca_pem: Any = None, **kwargs: Any):
    """Supply the configured CA only to this connection; no trust downgrade."""
    if kwargs.get("sslmode") not in {"verify-ca", "verify-full"} or not ssl_ca_pem:
        return psycopg2.connect(**kwargs)
    try:
        pem = normalize_ca_pem(ssl_ca_pem)
    except ValueError as exc:
        raise SourceFetchError(str(exc)) from exc
    if not pem:
        raise SourceFetchError("Configured CA certificate bundle is empty")
    with NamedTemporaryFile(mode="w", encoding="ascii", prefix="gdc-pg-ca-", suffix=".pem") as ca:
        ca.write(pem)
        ca.flush()
        return psycopg2.connect(sslrootcert=ca.name, **kwargs)


def safe_connection_error(exc: Exception) -> str:
    message = str(exc)
    lower = message.lower()
    if "root certificate file" in lower or "sslrootcert" in lower:
        return "PostgreSQL CA verification failed: provide a valid CA bundle in the Connector or configure the service account root certificate."
    if "certificate verify failed" in lower or "server certificate" in lower:
        return "PostgreSQL server certificate verification failed. Check the CA chain and, for VERIFY_FULL, the database host name."
    return message
