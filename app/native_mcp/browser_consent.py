"""Unmounted browser authorization lifecycle, not product authentication."""
from dataclasses import asdict
import re
import secrets
from urllib.parse import urlencode, urlsplit, urlunsplit

from sqlalchemy import BigInteger, Column, JSON, String, Table, delete, func, insert, select, update

from app.native_mcp.consent_contract import ConsentRequest
from app.native_mcp.grant_store import (
    GrantRejected, grant_metadata, _proof_digest, lock_client, bound_lock_wait,
    clients, client_scope_key, is_client_revoked,
)
from app.native_mcp.client_contract import RegisteredClient

requests = Table(
    "mcp_browser_authorizations", grant_metadata,
    Column("digest", String(64), primary_key=True),
    Column("issuer", String(2048), nullable=False),
    Column("resource", String(2048), nullable=False),
    Column("browser_digest", String(64), nullable=False),
    Column("binding", JSON, nullable=False),
    Column("human_digest", String(64)),
    Column("expires_at", BigInteger, nullable=False, index=True),
)


class BrowserConsent:
    def __init__(self, *, store, authority, lifetime: int, capacity: int):
        if (type(lifetime) is not int or not 1 <= lifetime <= 900
                or type(capacity) is not int or not 1 <= capacity <= 10000):
            raise ValueError("explicit browser request bounds required")
        self.store, self.authority = store, authority
        self.lifetime, self.capacity = lifetime, capacity

    def _scope(self):
        return (requests.c.issuer == self.store.issuer,
                requests.c.resource == self.store.resource)

    def _enabled(self):
        if self.store.enabled() is not True:
            raise GrantRejected()

    def _now(self, conn):
        return int(conn.execute(select(func.extract("epoch", func.clock_timestamp()))).scalar_one())

    def _registered(self, conn, binding):
        if (type(binding) is not ConsentRequest or binding.resource != self.store.resource
                or binding.scope != "control.read" or type(binding.client_revision) is not int
                or type(binding.challenge) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{43}", binding.challenge)
                or type(binding.state) is not str or not 0 < len(binding.state) <= 512
                or type(binding.client_id) is not str or not 0 < len(binding.client_id) <= 255):
            raise GrantRejected()
        lock_client(conn, self.store.issuer, self.store.resource, binding.client_id)
        if is_client_revoked(conn, self.store.issuer, self.store.resource, binding.client_id):
            raise GrantRejected()
        row = conn.execute(select(clients).where(
            clients.c.key == client_scope_key(self.store.issuer, self.store.resource, binding.client_id),
            clients.c.issuer == self.store.issuer, clients.c.resource == self.store.resource,
            clients.c.client_id == binding.client_id)).one_or_none()
        if row is None:
            raise GrantRejected()
        profile = RegisteredClient(row.client_id, tuple(row.redirect_uris), row.revision)
        if binding.client_revision != profile.revision or binding.redirect_uri not in profile.redirect_uris:
            raise GrantRejected()
        return row.client_name

    def begin(self, binding, *, browser_proof):
        self._enabled()
        browser_digest = _proof_digest(browser_proof)
        reference = secrets.token_urlsafe(32)
        with self.store.engine.begin() as conn:
            # A separate per-scope lock serializes capacity and expired-row
            # cleanup; no untrusted key allocates an independent scope.
            lock_client(conn, self.store.issuer, self.store.resource,
                        "", exclusive=True)
            now = self._now(conn)
            conn.execute(delete(requests).where(*self._scope(), requests.c.expires_at <= now))
            count = conn.execute(select(func.count()).select_from(requests).where(*self._scope())).scalar_one()
            if count >= self.capacity:
                raise GrantRejected()
            self._registered(conn, binding)
            conn.execute(insert(requests).values(digest=_proof_digest(reference),
                issuer=self.store.issuer, resource=self.store.resource, browser_digest=browser_digest,
                binding=asdict(binding), human_digest=None, expires_at=now+self.lifetime))
        return reference

    def _load(self, conn, reference, browser_proof, human):
        self._enabled()
        bound_lock_wait(conn)
        digest = _proof_digest(reference)
        row = conn.execute(select(requests).where(*self._scope(),requests.c.digest==digest)
            .with_for_update()).one_or_none()
        if (row is None or row.expires_at <= self._now(conn)
                or row.browser_digest != _proof_digest(browser_proof)):
            raise GrantRejected()
        proof = _proof_digest(human.proof)
        if row.human_digest is not None and row.human_digest != proof:
            raise GrantRejected()
        self.store._admit(human.identity)
        binding = ConsentRequest(**row.binding)
        name = self._registered(conn, binding)
        return row, binding, name, proof

    def review(self, request, *, reference, browser_proof):
        human = self.authority.authenticate_human(request)
        with self.store.engine.begin() as conn:
            row, binding, name, proof = self._load(conn, reference, browser_proof, human)
            conn.execute(update(requests).where(requests.c.digest==row.digest).values(human_digest=proof))
            return {"client_id":binding.client_id, "client_name":name,
                    "redirect_uri":binding.redirect_uri, "resource":binding.resource,
                    "scope":binding.scope, "client_revision":binding.client_revision}

    def complete(self, request, *, reference, browser_proof, approved):
        if type(approved) is not bool:
            raise GrantRejected()
        human = self.authority.authenticate_human(request)
        with self.store.engine.begin() as conn:
            row,binding,_,proof=self._load(conn,reference,browser_proof,human)
            if row.human_digest != proof:
                raise GrantRejected()
            # Reverify the actual JWT and its JTI immediately before issuance.
            if self.authority.authenticate_human(request) != human:
                raise GrantRejected()
            if approved:
                code=self.store._start_code_in_transaction(conn,identity=human.identity,
                    client_id=binding.client_id,redirect_uri=binding.redirect_uri,
                    registered_redirect_uri=binding.redirect_uri,challenge=binding.challenge,
                    resource=binding.resource,consented=True,client_revision=binding.client_revision)
                parameters={"code":code}
            else:
                parameters={"error":"access_denied"}
            conn.execute(delete(requests).where(requests.c.digest==row.digest))
            parts=urlsplit(binding.redirect_uri)
            query=parts.query+("&" if parts.query else "")+urlencode(
                parameters|{"state":binding.state,"iss":self.store.issuer})
            return urlunsplit(parts._replace(query=query))
