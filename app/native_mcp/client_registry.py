"""Unmounted persistent public-client registry; no autonomous enrollment.

A trusted provisioning adapter approves the metadata before insertion.
Registration identifies a client; it never grants product access.
"""
import secrets
import anyio
from dataclasses import replace
from collections.abc import Callable
from sqlalchemy import insert, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from app.native_mcp.client_contract import ClientMetadata, RegisteredClient, parse_metadata
from app.native_mcp.grant_store import (clients, grants, client_revocations,
    client_scope_key, is_client_revoked, lock_client)
from app.native_mcp.cimd_resolver import fetch_cimd
from app.native_mcp.admission import AdmissionPolicy, ClientAdmission

class ClientRegistry:
    """Versioned registration records scoped to one issuer/resource.

    Revocation retains the last approved registration and persistent tombstone.
    CIMD discovery and versioned refresh are separate trusted operations.
    """
    def __init__(self, engine: Engine, *, issuer: str, resource: str,
                 approve_metadata: Callable[[ClientMetadata], bool],
                 admission_policy: AdmissionPolicy):
        if engine.dialect.name!="postgresql" or not issuer or not resource or not callable(approve_metadata):
            raise ValueError("explicit client registry authority required")
        self.engine,self.issuer,self.resource=engine,issuer,resource
        self.approve_metadata=approve_metadata
        self.admission=ClientAdmission(engine,issuer,resource,admission_policy)

    def _key(self, client_id: str) -> str:
        return client_scope_key(self.issuer, self.resource, client_id)

    def _persist(self, metadata: ClientMetadata) -> RegisteredClient:
        try:
            allowed=self.approve_metadata(metadata) is True
        except Exception:
            allowed=False
        if not allowed:
            raise ValueError("client registration not approved")
        client=metadata.client
        try:
            with self.engine.begin() as conn:
                self.admission.require_capacity(conn)
                lock_client(conn, self.issuer, self.resource, client.client_id, exclusive=True)
                if is_client_revoked(conn, self.issuer, self.resource, client.client_id):
                    raise ValueError("client identifier already registered")
                conn.execute(insert(clients).values(key=self._key(client.client_id),issuer=self.issuer,resource=self.resource,
                    client_id=client.client_id,client_name=metadata.name,kind=metadata.kind,
                    redirect_uris=list(client.redirect_uris),revision=1))
        except IntegrityError:
            raise ValueError("client identifier already registered") from None
        return replace(client, revision=1)

    def register_public(self, raw: bytes) -> RegisteredClient:
        self.admission.charge_registration()
        return self._persist(parse_metadata(raw,client_id=secrets.token_urlsafe(24),cimd=False))

    def import_cimd(self, client_id: str, raw: bytes) -> RegisteredClient:
        self.admission.charge_registration()
        return self._persist(parse_metadata(raw,client_id=client_id,cimd=True))

    async def discover_cimd(self, client_id: str, *,
                            authorize_retrieval: Callable[[], bool]) -> RegisteredClient:
        """Explicit trusted provisioning path; not an OAuth request handler.

        The caller must bind the authority callback to the verified human
        session. Registration approval remains separate. Existing records
        are not changed by discovery; refresh is a separate reviewed operation.
        """
        def require_authority():
            try:
                allowed = authorize_retrieval() is True
            except Exception:
                allowed = False
            if not allowed:
                raise ValueError("metadata retrieval not permitted")

        def preflight():
            require_authority()
            with self.engine.connect() as conn:
                if is_client_revoked(conn, self.issuer, self.resource, client_id):
                    raise ValueError("client identifier already registered")
            if self.lookup(client_id) is not None:
                raise ValueError("client identifier already registered")

        def persist(metadata):
            require_authority()
            return self._persist(metadata)

        await anyio.to_thread.run_sync(preflight)
        await anyio.to_thread.run_sync(self.admission.charge_registration)
        async with self.admission.retrieval():
            metadata = await fetch_cimd(client_id, authenticated=True)
        if (type(metadata) is not ClientMetadata or metadata.kind != "cimd"
                or metadata.client.client_id != client_id):
            raise ValueError("metadata client identifier mismatch")
        return await anyio.to_thread.run_sync(persist, metadata)

    async def refresh_cimd(self, client_id: str, *,
                           authorize_retrieval: Callable[[], bool],
                           approve_change: Callable[[ClientMetadata, ClientMetadata], bool]) -> RegisteredClient:
        """Review exact metadata changes; require explicit approval of a new revision."""
        def require_authority():
            try:
                allowed = authorize_retrieval() is True
            except Exception:
                allowed = False
            if not allowed:
                raise ValueError("metadata retrieval not permitted")

        def snapshot(conn):
            if is_client_revoked(conn, self.issuer, self.resource, client_id):
                raise ValueError("client not active")
            row = conn.execute(select(clients).where(
                clients.c.key == self._key(client_id), clients.c.issuer == self.issuer,
                clients.c.resource == self.resource, clients.c.client_id == client_id,
                clients.c.kind == "cimd",
            )).one_or_none()
            if row is None:
                raise ValueError("client not active")
            return ClientMetadata(RegisteredClient(row.client_id, tuple(row.redirect_uris),
                                                   row.revision), row.client_name, row.kind)

        def preflight():
            require_authority()
            with self.engine.begin() as conn:
                lock_client(conn, self.issuer, self.resource, client_id)
                return snapshot(conn)

        def apply(old, proposed):
            require_authority()
            changed = (old.name != proposed.name or
                       set(old.client.redirect_uris) != set(proposed.client.redirect_uris))
            if changed:
                try:
                    allowed = approve_change(old, proposed) is True and self.approve_metadata(proposed) is True
                except Exception:
                    allowed = False
                if not allowed:
                    raise ValueError("metadata change not approved")
            with self.engine.begin() as conn:
                lock_client(conn, self.issuer, self.resource, client_id, exclusive=True)
                require_authority()
                if snapshot(conn) != old:
                    raise ValueError("metadata revision changed")
                if not changed:
                    return old.client
                revision = old.client.revision + 1
                conn.execute(update(clients).where(clients.c.key == self._key(client_id)).values(
                    client_name=proposed.name, redirect_uris=list(proposed.client.redirect_uris),
                    revision=revision))
                conn.execute(update(grants).where(grants.c.issuer == self.issuer,
                    grants.c.resource == self.resource, grants.c.client_id == client_id).values(revoked=True))
                return replace(proposed.client, revision=revision)

        if type(client_id) is not str or not 0 < len(client_id) <= 255:
            raise ValueError("invalid client identifier")
        old = await anyio.to_thread.run_sync(preflight)
        async with self.admission.retrieval():
            proposed = await fetch_cimd(client_id, authenticated=True)
        if (type(proposed) is not ClientMetadata or proposed.kind != "cimd"
                or proposed.client.client_id != client_id or proposed.client.revision != 0):
            raise ValueError("metadata client identifier mismatch")
        return await anyio.to_thread.run_sync(apply, old, proposed)

    def revoke_client(self, client_id: str, *, authorize_revocation: Callable[[], bool]) -> bool:
        """Trusted isolated lifecycle operation, not a public endpoint."""
        if type(client_id) is not str or not 0 < len(client_id) <= 255:
            raise ValueError("invalid client identifier")
        try:
            allowed = authorize_revocation() is True
        except Exception:
            allowed = False
        if not allowed:
            raise ValueError("client revocation not approved")
        with self.engine.begin() as conn:
            lock_client(conn, self.issuer, self.resource, client_id, exclusive=True)
            if is_client_revoked(conn, self.issuer, self.resource, client_id):
                return False
            key = self._key(client_id)
            if conn.execute(select(clients.c.key).where(
                clients.c.key == key, clients.c.issuer == self.issuer,
                clients.c.resource == self.resource, clients.c.client_id == client_id,
            )).scalar_one_or_none() is None:
                return False
            conn.execute(insert(client_revocations).values(key=key,
                issuer=self.issuer, resource=self.resource, client_id=client_id))
            conn.execute(update(grants).where(grants.c.issuer == self.issuer,
                grants.c.resource == self.resource, grants.c.client_id == client_id,
            ).values(revoked=True))
            return True

    def lookup(self, client_id: str) -> RegisteredClient | None:
        if type(client_id) is not str or not 0<len(client_id)<=255:
            return None
        with self.engine.begin() as conn:
            lock_client(conn, self.issuer, self.resource, client_id)
            if is_client_revoked(conn, self.issuer, self.resource, client_id):
                return None
            row=conn.execute(select(clients).where(clients.c.key==self._key(client_id),clients.c.issuer==self.issuer,
                clients.c.resource==self.resource,clients.c.client_id==client_id)).one_or_none()
        if row is None:
            return None
        return RegisteredClient(row.client_id,tuple(row.redirect_uris),row.revision)
