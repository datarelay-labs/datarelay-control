"""Internal revision-safe scalar rollback using existing product configuration services.

A historical value and a review are not mutation authority. No public mount.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal, get_args

from pydantic import AwareDatetime
from sqlalchemy import select, text

from app.audit.models import AuditLog
from app.auth.route_access import evaluate_http_access
from app.config import settings
from app.config_concurrency import as_utc
from app.connectors.source_reference import PositiveId
from app.native_mcp.configuration_review import (
    ConfigurationReview, FieldChange, _actor, _canonical, build_review, read_only_review, verify_review,
)
from app.native_mcp.topology_plan import DraftModel, TopologyRejected
from app.native_mcp.topology_transaction import _lock_rows
from app.platform_admin import journal
from app.platform_admin.config_rollback_service import _capture_live, current_entity_config_version
from app.platform_admin.models import PlatformConfigVersion
from app.routes.models import Route
from app.routes.schemas import RouteFailurePolicy, RouteUpdate
from app.routes.service import stage_route_update
from app.runners import stream_runtime_lock
from app.scheduler import runtime_state
from app.streams.models import Stream
from app.streams.schemas import StreamUpdate
from app.streams.service import stage_stream_update

_FIELDS = {"STREAM_CONFIG": "polling_interval", "ROUTE_CONFIG": "failure_policy"}
_POLICIES = frozenset(get_args(RouteFailurePolicy))


class RollbackDraft(DraftModel):
    entity_type: Literal["STREAM_CONFIG", "ROUTE_CONFIG"]
    entity_id: PositiveId
    stream_id: PositiveId
    source_version_row_id: PositiveId
    expected_version: PositiveId
    expected_updated_at: AwareDatetime
    target: Literal["before", "after"]


@dataclass(frozen=True)
class RollbackReceipt:
    entity_type: str
    entity_id: int
    source_version_row_id: int
    previous_version: int
    new_version: int
    updated_at: str
    review_fingerprint: str
    checkpoint_advanced: bool = False
    activated: bool = False


def _draft(draft):
    if type(draft) is not RollbackDraft:
        raise TopologyRejected("ROLLBACK_DRAFT_REQUIRED")
    return RollbackDraft.model_validate(draft.model_dump())


def _valid_value(field, value):
    if field == "polling_interval":
        return type(value) is int and 1 <= value <= 2**31 - 1
    return type(value) is str and value in _POLICIES


def _prepare(db, draft, *, locked=False):
    if locked:
        _lock_rows(db, Stream.__table__, [draft.stream_id])
        if draft.entity_type == "ROUTE_CONFIG":
            _lock_rows(db, Route.__table__, [draft.entity_id])
        db.expire_all()
    stream = db.get(Stream, draft.stream_id)
    if stream is None or stream.enabled or stream.status != "STOPPED":
        raise TopologyRejected("ROLLBACK_STOPPED_STREAM_REQUIRED")
    if (runtime_state.is_stream_worker_alive(draft.stream_id)
            or not locked and (stream_runtime_lock.is_held("run", draft.stream_id)
                               or stream_runtime_lock.is_held("worker", draft.stream_id))):
        raise TopologyRejected("ROLLBACK_RUNTIME_ACTIVE")
    row = stream if draft.entity_type == "STREAM_CONFIG" else db.get(Route, draft.entity_id)
    if (row is None or row.id != draft.entity_id
            or draft.entity_type == "ROUTE_CONFIG" and row.stream_id != draft.stream_id
            or as_utc(row.updated_at) != draft.expected_updated_at):
        raise TopologyRejected("ROLLBACK_LIVE_REVISION_STALE")
    tip = current_entity_config_version(db, entity_type=draft.entity_type, entity_id=draft.entity_id)
    if tip != draft.expected_version:
        raise TopologyRejected("ROLLBACK_HISTORY_REVISION_STALE")
    stmt = select(PlatformConfigVersion).where(PlatformConfigVersion.id == draft.source_version_row_id)
    if locked:
        stmt = stmt.with_for_update()
    history = db.scalar(stmt)
    if (history is None or history.entity_type != draft.entity_type
            or history.entity_id != draft.entity_id or history.version > tip):
        raise TopologyRejected("ROLLBACK_HISTORY_CONTEXT_MISMATCH")
    target = history.snapshot_before_json if draft.target == "before" else history.snapshot_after_json
    current = _capture_live(db, draft.entity_type, draft.entity_id)
    field = _FIELDS[draft.entity_type]
    # Restore one explicit safe scalar, never the complete historical document.
    # The full masked snapshots are bound as digests, not returned to callers.
    if (type(target) is not dict or target.get("kind") != draft.entity_type
            or target.get("stream_id") != draft.stream_id
            or draft.entity_type == "ROUTE_CONFIG" and (
                target.get("route_id") != row.id or target.get("destination_id") != row.destination_id)
            or not _valid_value(field, target.get(field))
            or not _valid_value(field, current.get(field))):
        raise TopologyRejected("ROLLBACK_HISTORY_CONTEXT_MISMATCH")
    if current[field] == target[field]:
        raise TopologyRejected("ROLLBACK_NO_CHANGE")
    changes = (FieldChange(draft.entity_type, draft.entity_id, field, current[field], target[field]),)
    prepared = {"source_version": history.version, "tip": tip,
                "live_revision": as_utc(row.updated_at),
                "current_digest": sha256(_canonical(current)).hexdigest(),
                "target_digest": sha256(_canonical(target)).hexdigest()}
    return prepared, changes


def review_scalar_rollback(factory, draft, *, request):
    draft = _draft(draft)
    def review(db):
        prepared, changes = _prepare(db, draft)
        return build_review(factory, "revision.scalar_rollback", draft, prepared, changes, request)
    return read_only_review(factory, review)


@contextmanager
def _runtime_exclusion(stream_id):
    # Use the existing same-host locks, not a competing scheduler/runner.
    if not stream_runtime_lock.try_acquire("worker", stream_id):
        raise TopologyRejected("ROLLBACK_RUNTIME_ACTIVE")
    try:
        if not stream_runtime_lock.try_acquire("run", stream_id):
            raise TopologyRejected("ROLLBACK_RUNTIME_ACTIVE")
        try:
            yield
        finally:
            stream_runtime_lock.release("run", stream_id)
    finally:
        stream_runtime_lock.release("worker", stream_id)


def apply_reviewed_scalar_rollback(factory, draft, *, request, review: ConfigurationReview):
    """Trusted internal caller owns explicit approval; recheck under product locks.

    Existing stage services journal a new monotonic version. The old reviewed
    tip and row revision cannot be applied again. No checkpoint or activation.
    """
    draft = _draft(draft)
    # Preserve the existing product's Administrator-only snapshot apply
    # rule even though the actual scalar update uses a regular stage service.
    role = _actor(request)[2]
    path = settings.API_PREFIX.rstrip("/") + f"/admin/config-versions/{draft.source_version_row_id}/apply-snapshot"
    if evaluate_http_access(role=role, method="POST", path=path) is not None:
        raise TopologyRejected("ROLLBACK_ROLE_FORBIDDEN")
    try:
        with _runtime_exclusion(draft.stream_id), factory.begin() as db:
            if db.get_bind().dialect.name != "postgresql":
                raise TopologyRejected("POSTGRESQL_TRANSACTION_REQUIRED")
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            prepared, changes = _prepare(db, draft, locked=True)
            fingerprint = verify_review(factory, review, "revision.scalar_rollback",
                                        draft, prepared, changes, request)
            field, value = changes[0].field, changes[0].after
            before = _capture_live(db, draft.entity_type, draft.entity_id)
            if draft.entity_type == "STREAM_CONFIG":
                row = stage_stream_update(db, draft.entity_id, StreamUpdate(
                    expected_updated_at=draft.expected_updated_at, polling_interval=value), request)
            else:
                row = stage_route_update(db, draft.entity_id, RouteUpdate(
                    expected_updated_at=draft.expected_updated_at, failure_policy=value), request)
            after = _capture_live(db, draft.entity_type, draft.entity_id)
            if after != {**before, field: value}:
                raise TopologyRejected("ROLLBACK_EFFECT_MISMATCH")
            new_version = current_entity_config_version(db, entity_type=draft.entity_type,
                                                        entity_id=draft.entity_id)
            if new_version is None or new_version <= draft.expected_version:
                raise TopologyRejected("ROLLBACK_HISTORY_WRITE_REQUIRED")
            journal.record_audit_event(db, action="MCP_SCALAR_ROLLBACK_APPLIED",
                entity_type=draft.entity_type, entity_id=draft.entity_id, request=request,
                details={"source_version_row_id": draft.source_version_row_id,
                         "target": draft.target, "previous_version": draft.expected_version,
                         "new_version": new_version, "review_fingerprint": fingerprint,
                         "field": field, "actor_role": _actor(request)[2],
                         "draft_digest": sha256(_canonical(draft)).hexdigest(),
                         "updated_at": as_utc(row.updated_at).isoformat()})
            receipt = RollbackReceipt(draft.entity_type, draft.entity_id, draft.source_version_row_id,
                draft.expected_version, new_version, as_utc(row.updated_at).isoformat(), fingerprint)
        return receipt
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("ROLLBACK_OUTCOME_UNCONFIRMED") from None

def read_scalar_rollback_receipt(factory, draft, *, request, review):
    """Read historical commit evidence, never authorize or repeat a rollback."""
    draft = _draft(draft)
    if (type(review) is not ConfigurationReview or review._factory is not factory
            or review.operation != "revision.scalar_rollback"
            or review._actor != _actor(request) or review._draft_bytes != _canonical(draft)):
        raise TopologyRejected("REVIEW_CONTEXT_MISMATCH")
    return read_scalar_rollback_receipt_by_reference(factory, draft, request=request,
                                                      fingerprint=review.fingerprint)


def read_scalar_rollback_receipt_by_reference(factory, draft, *, request, fingerprint):
    """Restart-independent historical evidence; never a grant to apply.

    Caller must establish current authenticated product identity. Only the
    exact committed actor, original draft digest and review fingerprint match.
    Older receipts without a draft digest are deliberately not reconstructed.
    """
    draft = _draft(draft)
    actor = _actor(request)
    if (type(fingerprint) is not str or len(fingerprint) != 64
            or any(c not in "0123456789abcdef" for c in fingerprint)):
        raise TopologyRejected("ROLLBACK_RECEIPT_REFERENCE_INVALID")
    def read(db):
        rows = db.scalars(select(AuditLog).where(
            AuditLog.action == "MCP_SCALAR_ROLLBACK_APPLIED",
            AuditLog.entity_type == draft.entity_type, AuditLog.entity_id == draft.entity_id,
            AuditLog.metadata_json["review_fingerprint"].astext == fingerprint,
        ).limit(2)).all()
        if not rows:
            return None
        if len(rows) != 1:
            raise TopologyRejected("ROLLBACK_RECEIPT_CONFLICT")
        row = rows[0]
        meta = row.metadata_json
        if (not isinstance(meta, dict) or row.result != "success" or row.actor_user_id != actor[0]
                or row.actor_username != actor[1]
                or meta.get("actor_role") != actor[2]
                or meta.get("draft_digest") != sha256(_canonical(draft)).hexdigest()
                or meta.get("source_version_row_id") != draft.source_version_row_id
                or meta.get("previous_version") != draft.expected_version
                or meta.get("target") != draft.target
                or meta.get("field") != _FIELDS[draft.entity_type]
                or type(meta.get("new_version")) is not int
                or meta["new_version"] <= draft.expected_version
                or type(meta.get("updated_at")) is not str):
            raise TopologyRejected("ROLLBACK_RECEIPT_MISMATCH")
        return RollbackReceipt(draft.entity_type, draft.entity_id, draft.source_version_row_id,
            draft.expected_version, meta["new_version"], meta["updated_at"], fingerprint)
    return read_only_review(factory, read)


def preview_scalar_rollback(db, draft):
    draft = _draft(draft)
    prepared, changes = _prepare(db, draft)
    return prepared["source_version"], changes[0]
