"""Unmounted consent persistence; not a login/consent UI or public API.

A trusted Control-owned adapter must verify the current human identity,
CSRF/session binding and explicit consent before recording approval. No
caller-provided identity or unauthenticated approval endpoint is accepted.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict
from sqlalchemy import BigInteger, Boolean, Column, Integer, String, Table, insert, select, update
from sqlalchemy.engine import Engine
from app.native_mcp.grant_store import Identity, GrantRejected, grant_metadata, _proof_digest
from app.native_mcp.consent_contract import ConsentRequest

consents = Table(
    "mcp_resource_consents", grant_metadata,
    Column("digest", String(64), primary_key=True),
    Column("issuer", String(2048), nullable=False),
    Column("resource", String(2048), nullable=False),
    Column("request_digest", String(64), nullable=False),
    Column("session_digest", String(64), nullable=False),
    Column("subject", Integer, nullable=False),
    Column("token_epoch", Integer, nullable=False),
    Column("role", String(32), nullable=False),
    Column("mfa_verified", Boolean, nullable=False),
    Column("expires_at", BigInteger, nullable=False, index=True),
    Column("used", Boolean, nullable=False),
)


def _binding_digest(binding: ConsentRequest) -> str:
    if type(binding) is not ConsentRequest:
        raise GrantRejected()
    data=json.dumps(asdict(binding),sort_keys=True,separators=(",",":"),ensure_ascii=True)
    if len(data)>8192:
        raise GrantRejected()
    return hashlib.sha256(data.encode("ascii")).hexdigest()


class ConsentStore:
    def __init__(self, engine: Engine, *, issuer: str, resource: str, lifetime: int,
                 current_identity: Callable[[Identity],bool],
                 enabled: Callable[[],bool], clock: Callable[[],float]=time.time):
        if (engine.dialect.name!="postgresql" or type(lifetime) is not int or lifetime<=0
                or not callable(current_identity) or not callable(enabled)
                or not issuer or not resource):
            raise ValueError("explicit consent authority required")
        self.engine,self.issuer,self.resource=engine,issuer,resource
        self.lifetime,self.current_identity,self.enabled,self.clock=lifetime,current_identity,enabled,clock

    def _admit(self, identity):
        try:
            allowed=self.enabled() is True and self.current_identity(identity) is True
        except Exception:
            allowed=False
        if not allowed:
            raise GrantRejected()

    def approve(self, *, binding: ConsentRequest, identity: Identity,
                session_proof: str, explicitly_approved: bool) -> str:
        """Called only after trusted interactive approval, not directly from HTTP."""
        if (type(binding) is not ConsentRequest or binding.resource!=self.resource
                or binding.scope!="control.read" or explicitly_approved is not True
                or type(identity) is not Identity):
            raise GrantRejected()
        session_digest=_proof_digest(session_proof)
        request_digest=_binding_digest(binding)
        self._admit(identity)
        receipt=secrets.token_urlsafe(32)
        with self.engine.begin() as conn:
            conn.execute(insert(consents).values(
                digest=_proof_digest(receipt),issuer=self.issuer,resource=self.resource,
                request_digest=request_digest,session_digest=session_digest,
                subject=identity.subject,token_epoch=identity.token_epoch,
                role=identity.role,mfa_verified=identity.mfa_verified,
                expires_at=int(self.clock())+self.lifetime,used=False))
        return receipt

    def consume(self, *, receipt: str, binding: ConsentRequest,
                identity: Identity, session_proof: str) -> Identity:
        """The adapter supplies the currently verified human and session proof.

        A failed or mismatched attempt never consumes another user's approval.
        Concurrent valid consumption serializes on the receipt row.
        """
        if (type(binding) is not ConsentRequest or binding.resource!=self.resource
                or type(identity) is not Identity):
            raise GrantRejected()
        digest=_proof_digest(receipt)
        request_digest=_binding_digest(binding)
        session_digest=_proof_digest(session_proof)
        with self.engine.begin() as conn:
            row=conn.execute(select(consents).where(consents.c.digest==digest).with_for_update()).one_or_none()
            if (row is None or row.used or row.expires_at<=int(self.clock())
                    or row.issuer!=self.issuer or row.resource!=self.resource
                    or row.request_digest!=request_digest or row.session_digest!=session_digest
                    or Identity(row.subject,row.token_epoch,row.role,row.mfa_verified)!=identity):
                raise GrantRejected()
            self._admit(identity)
            conn.execute(update(consents).where(consents.c.digest==digest).values(used=True))
            return identity
