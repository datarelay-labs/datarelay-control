"""Isolated, durable scope-wide client admission; no product endpoint."""
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
import secrets

import anyio
from sqlalchemy import BigInteger, Column, Integer, JSON, String, Table, func, select, update
from sqlalchemy.dialects.postgresql import insert

from app.native_mcp.grant_store import clients, client_scope_key, grant_metadata, bound_lock_wait


@dataclass(frozen=True)
class AdmissionPolicy:
    window_seconds: int
    registration_attempts: int
    retrieval_attempts: int
    registry_capacity: int
    retrieval_concurrency: int
    lease_seconds: int

    def __post_init__(self):
        limits = ((self.window_seconds, 1, 86400),
                  (self.registration_attempts, 1, 100000),
                  (self.retrieval_attempts, 1, 100000),
                  (self.registry_capacity, 1, 100000),
                  (self.retrieval_concurrency, 1, 64),
                  (self.lease_seconds, 10, 300))
        if any(type(v) is not int or not lo <= v <= hi for v, lo, hi in limits):
            raise ValueError("invalid client admission policy")


class AdmissionRejected(ValueError):
    def __init__(self):
        super().__init__("client admission limit reached")


admissions = Table(
    "mcp_resource_client_admission", grant_metadata,
    Column("key", String(64), primary_key=True),
    Column("issuer", String(2048), nullable=False),
    Column("resource", String(2048), nullable=False),
    Column("policy", JSON, nullable=False),
    Column("window_start", BigInteger, nullable=False),
    Column("registration_used", Integer, nullable=False),
    Column("retrieval_used", Integer, nullable=False),
    Column("leases", JSON, nullable=False),
)


class ClientAdmission:
    """All workers share a DB row per canonical issuer/resource.

    No per-request or per-attacker keys. Policy must match across workers;
    existing scope policy changes need a separate reviewed operation.
    All stored clients, including revoked records, consume capacity.
    """
    def __init__(self, engine, issuer, resource, policy):
        if type(policy) is not AdmissionPolicy:
            raise ValueError("explicit admission policy required")
        self.engine, self.issuer, self.resource, self.policy = engine, issuer, resource, policy
        self.key = client_scope_key(issuer, resource, "")

    def _locked(self, conn):
        bound_lock_wait(conn)
        now = int(conn.execute(select(func.extract("epoch", func.clock_timestamp()))).scalar_one())
        policy = asdict(self.policy)
        conn.execute(insert(admissions).values(
            key=self.key, issuer=self.issuer, resource=self.resource, policy=policy,
            window_start=now, registration_used=0, retrieval_used=0, leases={},
        ).on_conflict_do_nothing(index_elements=[admissions.c.key]))
        row = conn.execute(select(admissions).where(admissions.c.key == self.key).with_for_update()).one()
        if row.issuer != self.issuer or row.resource != self.resource or row.policy != policy:
            raise ValueError("client admission policy mismatch")
        # Time must be sampled after waiting for the row lock.
        now = int(conn.execute(select(func.extract("epoch", func.clock_timestamp()))).scalar_one())
        if now < row.window_start:
            raise AdmissionRejected()
        expired = now - row.window_start >= self.policy.window_seconds
        return dict(window_start=now if expired else row.window_start,
                    registration_used=0 if expired else row.registration_used,
                    retrieval_used=0 if expired else row.retrieval_used,
                    leases={k: v for k, v in row.leases.items() if v > now}), now

    def _save(self, conn, values):
        conn.execute(update(admissions).where(admissions.c.key == self.key).values(**values))

    def charge_registration(self):
        # This commits separately from parsing/approval/persistence. Rejected
        # metadata cannot refund the attempt budget.
        with self.engine.begin() as conn:
            values, _ = self._locked(conn)
            if values["registration_used"] >= self.policy.registration_attempts:
                raise AdmissionRejected()
            values["registration_used"] += 1
            self._save(conn, values)

    def require_capacity(self, conn):
        # Held until insertion commits. Scope lock precedes per-client lock.
        self._locked(conn)
        count = conn.execute(select(func.count()).select_from(clients).where(
            clients.c.issuer == self.issuer, clients.c.resource == self.resource,
        )).scalar_one()
        if count >= self.policy.registry_capacity:
            raise AdmissionRejected()

    def acquire_retrieval(self):
        with self.engine.begin() as conn:
            values, now = self._locked(conn)
            if (values["retrieval_used"] >= self.policy.retrieval_attempts
                    or len(values["leases"]) >= self.policy.retrieval_concurrency):
                raise AdmissionRejected()
            token = secrets.token_urlsafe(24)
            values["retrieval_used"] += 1
            values["leases"][token] = now + self.policy.lease_seconds
            self._save(conn, values)
            return token

    def release_retrieval(self, token):
        with self.engine.begin() as conn:
            values, _ = self._locked(conn)
            values["leases"].pop(token, None)
            self._save(conn, values)

    @asynccontextmanager
    async def retrieval(self):
        token = await anyio.to_thread.run_sync(self.acquire_retrieval)
        # Failed/cancelled retrievals retain the bounded lease until expiry.
        # A cancelled resolver may still have an outstanding OS DNS call.
        yield
        await anyio.to_thread.run_sync(self.release_retrieval, token)
