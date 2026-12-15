"""Unmounted persistent MCP grant lifecycle candidate.

Explicit PostgreSQL engine and trusted consent/current-identity adapter are
required. No production migrations, issuer endpoints or product auth changes.
The store never accepts a product JWT or caller-provided role as authority.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import re
import secrets
import time
import uuid
from collections.abc import Callable

from sqlalchemy import (
    BigInteger, Boolean, JSON, CheckConstraint, Column, ForeignKey, Integer,
    MetaData, String, Table, delete, func, insert, select, update,
)
from sqlalchemy.engine import Engine

# Separate metadata: importing this module cannot add tables to product
# bootstrap or Alembic. Fixture provisioning is explicit.
grant_metadata = MetaData()
grants = Table(
    "mcp_resource_grants", grant_metadata,
    Column("id", String(36), primary_key=True),
    Column("issuer", String(2048), nullable=False),
    Column("resource", String(2048), nullable=False),
    Column("client_id", String(255), nullable=False),
    Column("subject", Integer, nullable=False),
    Column("token_epoch", Integer, nullable=False),
    Column("role", String(32), nullable=False),
    Column("mfa_verified", Boolean, nullable=False),
    Column("scope", String(32), nullable=False),
    Column("redirect_uri", String(2048), nullable=False),
    Column("challenge", String(43), nullable=False),
    Column("expires_at", BigInteger, nullable=False, index=True),
    Column("revoked", Boolean, nullable=False),
    Column("generation", Integer, nullable=False),
    CheckConstraint("generation >= 0"),
)
proofs = Table(
    "mcp_resource_proofs", grant_metadata,
    Column("digest", String(64), primary_key=True),
    Column("grant_id", ForeignKey(grants.c.id, ondelete="CASCADE"), nullable=False, index=True),
    Column("kind", String(8), nullable=False),
    Column("generation", Integer, nullable=False),
    Column("expires_at", BigInteger, nullable=False),
    Column("used", Boolean, nullable=False),
    CheckConstraint("kind IN ('code', 'access', 'refresh')"),
)

clients = Table(
    "mcp_resource_clients", grant_metadata,
    Column("key", String(64), primary_key=True),
    Column("issuer", String(2048), nullable=False),
    Column("resource", String(2048), nullable=False),
    Column("client_id", String(255), nullable=False),
    Column("client_name", String(128), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("redirect_uris", JSON, nullable=False),
    Column("revision", BigInteger, nullable=False),
)

# Persistent tombstone survives grant expiry cleanup. Scope is exact.
client_revocations = Table(
    "mcp_resource_client_revocations", grant_metadata,
    Column("key", String(64), primary_key=True),
    Column("issuer", String(2048), nullable=False),
    Column("resource", String(2048), nullable=False),
    Column("client_id", String(255), nullable=False),
)


def client_scope_key(issuer, resource, client_id):
    return hashlib.sha256(json.dumps([issuer, resource, client_id],
        separators=(",", ":")).encode("utf-8")).hexdigest()


def bound_lock_wait(conn):
    # Candidate-local transaction setting; no database/server config change.
    conn.execute(select(func.set_config("lock_timeout", "2000ms", True)))


def lock_client(conn, issuer, resource, client_id, *, exclusive=False):
    # Shared for grant operations, exclusive for lifecycle changes.
    # Transaction lock is acquired before any grant row lock.
    bound_lock_wait(conn)
    key = int.from_bytes(bytes.fromhex(client_scope_key(
        issuer, resource, client_id))[:8], "big", signed=True)
    lock = func.pg_advisory_xact_lock if exclusive else func.pg_advisory_xact_lock_shared
    conn.execute(select(lock(key)))


def is_client_revoked(conn, issuer, resource, client_id):
    return conn.execute(select(client_revocations.c.key).where(
        client_revocations.c.key == client_scope_key(issuer, resource, client_id),
        client_revocations.c.issuer == issuer,
        client_revocations.c.resource == resource,
        client_revocations.c.client_id == client_id,
    )).scalar_one_or_none() is not None


class GrantRejected(ValueError):
    """Fixed rejection message; no token or account details."""
    def __init__(self):
        super().__init__("MCP grant not authorized")


@dataclass(frozen=True)
class Identity:
    """Result of trusted product identity verification, never a wire payload."""
    subject: int
    token_epoch: int
    role: str
    mfa_verified: bool


@dataclass(frozen=True)
class Binding:
    issuer: str
    resource: str
    client_id: str
    identity: Identity
    grant_id: str
    expires_at: int
    scope: str = "control.read"


@dataclass(frozen=True)
class TokenPair:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: int


@dataclass(frozen=True)
class Lifetime:
    """Explicit provisional policy values in seconds; no production defaults."""
    code: int
    access: int
    absolute: int

    def __post_init__(self):
        if any(type(v) is not int or v <= 0 for v in (self.code, self.access, self.absolute)):
            raise ValueError("positive integer lifetimes required")
        if self.code > self.absolute or self.access > self.absolute:
            raise ValueError("lifetime exceeds absolute grant limit")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _proof_digest(value: str) -> str:
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        raise GrantRejected()
    return _hash(value)


def pkce_s256(verifier: str) -> str:
    if type(verifier) is not str or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
        raise GrantRejected()
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def _identity(row) -> Identity:
    return Identity(row.subject, row.token_epoch, row.role, row.mfa_verified)


class GrantStore:
    """Database-serialized grant transitions; not a network-facing service.

    Caller must authenticate the OAuth client and verify registered redirect
    and explicit human consent before start_code. current_identity must
    recheck the existing product authority, including account/MFA/password
    state, on every call. No default authority or fallback.
    """
    def __init__(self, engine: Engine, *, issuer: str, resource: str,
                 lifetime: Lifetime, current_identity: Callable[[Identity], bool],
                 enabled: Callable[[], bool], clock: Callable[[], float] = time.time):
        if engine.dialect.name != "postgresql":
            raise ValueError("PostgreSQL required")
        if not callable(current_identity) or not callable(enabled) or not issuer or not resource:
            raise ValueError("explicit trusted authority and resource required")
        self.engine = engine
        self.issuer, self.resource = issuer, resource
        self.lifetime = lifetime
        self.current_identity, self.enabled, self.clock = current_identity, enabled, clock

    def _admit(self, identity: Identity):
        try:
            allowed = self.enabled() is True and self.current_identity(identity) is True
        except Exception:
            allowed = False
        if not allowed:
            raise GrantRejected()

    def _binding(self, row, expires_at):
        return Binding(row.issuer, row.resource, row.client_id, _identity(row), row.id,
                       expires_at, row.scope)

    def _issue(self, conn, grant_id, kind, generation, expires_at):
        raw = secrets.token_urlsafe(32)
        conn.execute(insert(proofs).values(digest=_hash(raw), grant_id=grant_id,
            kind=kind, generation=generation, expires_at=expires_at, used=False))
        return raw

    def start_code(self, *, identity: Identity, client_id: str, redirect_uri: str,
                   registered_redirect_uri: str, challenge: str,
                   resource: str, consented: bool, client_revision: int = 0) -> str:
        with self.engine.begin() as conn:
            return self._start_code_in_transaction(conn, identity=identity,
                client_id=client_id, redirect_uri=redirect_uri,
                registered_redirect_uri=registered_redirect_uri, challenge=challenge,
                resource=resource, consented=consented, client_revision=client_revision)

    def _start_code_in_transaction(self, conn, *, identity: Identity, client_id: str,
                   redirect_uri: str, registered_redirect_uri: str, challenge: str,
                   resource: str, consented: bool, client_revision: int) -> str:
        """Internal shared issuance, caller owns transaction and consent proof."""
        if (type(client_revision) is not int or client_revision < 0
                or consented is not True or resource != self.resource
                or not isinstance(identity, Identity)
                or type(identity.subject) is not int or identity.subject <= 0
                or type(identity.token_epoch) is not int or identity.token_epoch <= 0
                or type(identity.mfa_verified) is not bool
                or type(client_id) is not str or not 0 < len(client_id) <= 255
                or type(redirect_uri) is not str or not 0 < len(redirect_uri) <= 2048
                or redirect_uri != registered_redirect_uri
                or type(challenge) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge)):
            raise GrantRejected()
        self._admit(identity)
        now = int(self.clock())
        grant_id = str(uuid.uuid4())
        lock_client(conn, self.issuer, self.resource, client_id)
        if is_client_revoked(conn, self.issuer, self.resource, client_id):
            raise GrantRejected()
        registered = conn.execute(select(clients.c.revision, clients.c.redirect_uris).where(
            clients.c.key == client_scope_key(self.issuer, self.resource, client_id),
            clients.c.issuer == self.issuer, clients.c.resource == self.resource,
            clients.c.client_id == client_id,
        )).one_or_none()
        if registered is None:
            if client_revision != 0:
                raise GrantRejected()
        elif client_revision != registered.revision or redirect_uri not in registered.redirect_uris:
            raise GrantRejected()
        conn.execute(insert(grants).values(id=grant_id, issuer=self.issuer,
            resource=self.resource, client_id=client_id, subject=identity.subject,
            token_epoch=identity.token_epoch, role=identity.role,
            mfa_verified=identity.mfa_verified, scope="control.read",
            redirect_uri=redirect_uri, challenge=challenge,
            expires_at=now+self.lifetime.absolute, revoked=False, generation=0))
        return self._issue(conn, grant_id, "code", 0, now+self.lifetime.code)

    def _locked(self, conn, digest, kind):
        initial = conn.execute(select(grants.c.id, grants.c.client_id).join(
            proofs, proofs.c.grant_id == grants.c.id).where(
            proofs.c.digest == digest, proofs.c.kind == kind,
            grants.c.issuer == self.issuer, grants.c.resource == self.resource,
        )).one_or_none()
        if initial is None:
            raise GrantRejected()
        lock_client(conn, self.issuer, self.resource, initial.client_id)
        if is_client_revoked(conn, self.issuer, self.resource, initial.client_id):
            raise GrantRejected()
        # All mutations serialize on the parent row. Re-read the proof AFTER
        # the lock, so concurrent consumption is visible at READ COMMITTED.
        row = conn.execute(select(grants).where(grants.c.id == initial.id).with_for_update()).one_or_none()
        proof = conn.execute(select(proofs).where(proofs.c.digest == digest)).one_or_none()
        if row is None or proof is None:
            raise GrantRejected()
        return row, proof

    def _check(self, row, *, client_id, resource, now):
        if (row.revoked or row.expires_at <= now or row.issuer != self.issuer
                or resource != self.resource or row.resource != resource
                or row.client_id != client_id):
            raise GrantRejected()
        self._admit(_identity(row))

    def _rotate(self, conn, row, digest, now):
        generation = row.generation + 1
        expires_at = min(now+self.lifetime.access, row.expires_at)
        conn.execute(update(proofs).where(proofs.c.digest == digest).values(used=True))
        conn.execute(update(grants).where(grants.c.id == row.id).values(generation=generation))
        return TokenPair(self._issue(conn,row.id,"access",generation,expires_at),
                         self._issue(conn,row.id,"refresh",generation,row.expires_at), expires_at)

    def exchange_code(self, code: str, *, client_id: str, resource: str,
                      redirect_uri: str, verifier: str) -> TokenPair:
        digest, challenge = _proof_digest(code), pkce_s256(verifier)
        with self.engine.begin() as conn:
            row, proof = self._locked(conn,digest,"code")
            now = int(self.clock())
            self._check(row,client_id=client_id,resource=resource,now=now)
            if (proof.used or row.generation != 0 or proof.expires_at <= now
                    or redirect_uri != row.redirect_uri
                    or not hmac.compare_digest(challenge,row.challenge)):
                raise GrantRejected()
            return self._rotate(conn,row,digest,now)

    def refresh(self, token: str, *, client_id: str, resource: str) -> TokenPair:
        digest = _proof_digest(token)
        replay = False
        with self.engine.begin() as conn:
            row, proof = self._locked(conn,digest,"refresh")
            now = int(self.clock())
            self._check(row,client_id=client_id,resource=resource,now=now)
            if proof.expires_at <= now:
                raise GrantRejected()
            if proof.used or proof.generation != row.generation:
                # Commit family revocation BEFORE raising, otherwise the
                # transaction context would roll it back.
                conn.execute(update(grants).where(grants.c.id == row.id).values(revoked=True))
                replay = True
            else:
                result = self._rotate(conn,row,digest,now)
        if replay:
            raise GrantRejected()
        return result

    def verify_access(self, token: str) -> Binding:
        digest = _proof_digest(token)
        with self.engine.begin() as conn:
            row, proof = self._locked(conn,digest,"access")
            now = int(self.clock())
            self._check(row,client_id=row.client_id,resource=self.resource,now=now)
            if proof.generation != row.generation or proof.expires_at <= now:
                raise GrantRejected()
            return self._binding(row,proof.expires_at)

    def revoke(self, token: str, *, client_id: str, resource: str):
        digest = _proof_digest(token)
        with self.engine.begin() as conn:
            kind = conn.execute(select(proofs.c.kind).where(proofs.c.digest == digest)).scalar_one_or_none()
            if kind not in ("access","refresh"):
                raise GrantRejected()
            row,_ = self._locked(conn,digest,kind)
            if row.issuer != self.issuer or row.client_id != client_id or row.resource != resource or resource != self.resource:
                raise GrantRejected()
            conn.execute(update(grants).where(grants.c.id == row.id).values(revoked=True))

    def prune_expired(self, *, retention_seconds: int, batch_size: int) -> int:
        """Internal maintenance only; never a public tool or OAuth endpoint.

        Retain all proof generations for the entire absolute grant lifetime
        and explicit post-expiry retention. Skipping locked rows prevents
        maintenance from blocking a concurrent grant transition. The caller
        chooses policy/schedule; this candidate has no automatic job.
        """
        if (type(retention_seconds) is not int or retention_seconds < 0
                or type(batch_size) is not int or not 1 <= batch_size <= 1000):
            raise ValueError("invalid retention or batch size")
        cutoff = int(self.clock()) - retention_seconds
        with self.engine.begin() as conn:
            ids = list(conn.execute(
                select(grants.c.id).where(
                    grants.c.issuer == self.issuer,
                    grants.c.resource == self.resource,
                    grants.c.expires_at <= cutoff,
                ).order_by(grants.c.expires_at, grants.c.id)
                .limit(batch_size).with_for_update(skip_locked=True)
            ).scalars())
            if ids:
                conn.execute(delete(grants).where(grants.c.id.in_(ids)))
            return len(ids)
