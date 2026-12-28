"""Internal review evidence for existing revision-bound product mutations.

Not an access token, authorization decision, approval or idempotency store.
Only a trusted caller can retain and approve a review. No public mount.
"""
from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
import hashlib
import hmac
import json

from fastapi import Request
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.audit.service import audit_actor_from_request
from app.config_concurrency import as_utc
from app.native_mcp.topology_plan import TopologyRejected

MAX_REVIEW_BYTES = 512 * 1024


def _json_value(value):
    if isinstance(value, BaseModel):
        return _json_value(value.model_dump(mode="python"))
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _json_value(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, datetime):
        return as_utc(value).isoformat()
    if type(value) is dict:
        if any(type(k) is not str for k in value):
            raise TopologyRejected("REVIEW_INVALID")
        return {k: _json_value(v) for k, v in value.items()}
    if type(value) in (tuple, list):
        return [_json_value(v) for v in value]
    if value is None or type(value) in (str, bool, int, float):
        return value
    raise TopologyRejected("REVIEW_INVALID")


def _canonical(value):
    try:
        data = json.dumps(_json_value(value), sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True, allow_nan=False).encode("ascii")
        if len(data) > MAX_REVIEW_BYTES:
            raise TopologyRejected("REVIEW_TOO_LARGE")
        return data
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("REVIEW_INVALID") from None


def _actor(request):
    if not isinstance(request, Request):
        raise TopologyRejected("REVIEW_ACTOR_REQUIRED")
    actor = audit_actor_from_request(request)
    ctx = getattr(request.state, "auth", None)
    if (ctx is None or type(actor.actor_user_id) is not int or actor.actor_user_id <= 0
            or not isinstance(actor.actor_username, str) or not actor.actor_username
            or not isinstance(getattr(ctx, "role", None), str)):
        raise TopologyRejected("REVIEW_ACTOR_REQUIRED")
    return (actor.actor_user_id, actor.actor_username, ctx.role)


@dataclass(frozen=True)
class FieldChange:
    entity_type: str
    entity_id: int
    field: str
    before: str | int | bool | None
    after: str | int | bool | None


@dataclass(frozen=True)
class ConfigurationImpact:
    """Structural impact; actual prepared payload is bound separately."""
    scope: str
    scope_id: int | None
    action: str
    fields: tuple[str, ...] = ()


@dataclass(frozen=True, repr=False)
class ConfigurationReview:
    """Process-local evidence; never deserialize from client input."""
    operation: str
    _factory: sessionmaker
    _actor: tuple
    _draft_bytes: bytes
    _prepared_bytes: bytes
    _diff_bytes: bytes
    fingerprint: str
    changes: tuple[FieldChange | ConfigurationImpact, ...]
    persisted: bool = False
    activated: bool = False
    delivery_performed: bool = False


def build_review(factory, operation, draft, prepared, changes, request):
    if not isinstance(factory, sessionmaker):
        raise TopologyRejected("REVIEW_INVALID")
    actor = _actor(request)
    a, b, c = (_canonical(draft), _canonical(prepared), _canonical(changes))
    # Fingerprint is internal correlation, not a signature or bearer secret.
    fingerprint = hashlib.sha256(_canonical([operation, actor, a.decode("ascii"),
        b.decode("ascii"), c.decode("ascii")])).hexdigest()
    return ConfigurationReview(operation, factory, actor, a, b, c,
                               fingerprint, tuple(changes))


def verify_review(factory, review, operation, draft, prepared, changes, request):
    """Called INSIDE the mutation's existing locked transaction."""
    if type(review) is not ConfigurationReview or review._factory is not factory:
        raise TopologyRejected("REVIEW_CONTEXT_MISMATCH")
    current = build_review(factory, operation, draft, prepared, changes, request)
    if (review.operation != operation or review._actor != current._actor
            or not hmac.compare_digest(review._draft_bytes, current._draft_bytes)
            or not hmac.compare_digest(review._prepared_bytes, current._prepared_bytes)
            or not hmac.compare_digest(review._diff_bytes, current._diff_bytes)
            or not hmac.compare_digest(review.fingerprint, current.fingerprint)
            or review.changes != current.changes):
        raise TopologyRejected("REVIEW_CONTENT_CHANGED")
    return current.fingerprint


def read_only_review(factory, callback):
    """One coherent, non-persisting catalog snapshot; no external I/O."""
    if not isinstance(factory, sessionmaker):
        raise TopologyRejected("REVIEW_INVALID")
    try:
        with factory() as db:
            if db.get_bind().dialect.name != "postgresql":
                raise TopologyRejected("POSTGRESQL_TRANSACTION_REQUIRED")
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            with db.no_autoflush:
                return callback(db)
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("REVIEW_REJECTED") from None
