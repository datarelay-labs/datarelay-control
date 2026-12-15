"""Atomic receipt for the existing selected Stream start transaction.

A receipt records committed catalog effects only. It is neither a
deployment approval nor evidence that a scheduler delivered data.
"""
from dataclasses import dataclass

from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from app.audit.models import AuditLog
from app.config_concurrency import as_utc
from app.platform_admin import journal
from app.runtime.reviewed_operation import ReviewedStreamOperation, ReviewedOperationRejected

ACTION = "MCP_DEPLOY_COMMITTED"


class DeployCommitRejected(ValueError):
    pass


@dataclass(frozen=True, repr=False)
class DeployCommitAttempt(ReviewedStreamOperation):
    selected_route_ids: tuple[int, ...]
    unselected_route_ids: tuple[int, ...]

    def __post_init__(self):
        super().__post_init__()
        a, b = self.selected_route_ids, self.unselected_route_ids
        if (type(a) is not tuple or type(b) is not tuple or not a
                or any(type(r) is not int or r <= 0 for r in a + b)
                or len(set(a + b)) != len(a + b)
                or tuple(sorted(a)) != a or tuple(sorted(b)) != b):
            raise DeployCommitRejected("DEPLOY_COMMIT_SELECTION_INVALID")


@dataclass(frozen=True)
class DeployCommitReceipt:
    operation_id: str
    stream_id: int
    selected_route_ids: tuple[int, ...]
    unselected_route_ids: tuple[int, ...]
    stream_revision: str
    route_revisions: tuple[tuple[int, str], ...]
    catalog_committed: bool = True
    runtime_delivery_confirmed: bool = False


def _validate(db, attempt):
    if type(attempt) is not DeployCommitAttempt or db.get_bind().dialect.name != "postgresql":
        raise DeployCommitRejected("DEPLOY_COMMIT_ATTEMPT_REQUIRED")
    try:
        return attempt.actor()
    except ReviewedOperationRejected as exc:
        raise DeployCommitRejected("DEPLOY_COMMIT_CONTEXT_MISMATCH") from exc


def _query(attempt):
    return select(AuditLog).where(
        AuditLog.action == ACTION,
        AuditLog.metadata_json["operation_id"].astext == attempt.operation_id)


def lock_unused_deploy_attempt(db: Session, attempt: DeployCommitAttempt, stream_id: int, request,
                               selected, all_route_ids):
    _validate(db, attempt)
    if (attempt.stream_id != stream_id or attempt.request is not request
            or set(attempt.selected_route_ids) != set(selected)
            or set(attempt.selected_route_ids + attempt.unselected_route_ids) != set(all_route_ids)):
        raise DeployCommitRejected("DEPLOY_COMMIT_CONTEXT_MISMATCH")
    db.execute(text("SET LOCAL lock_timeout = '5s'"))
    db.execute(text("SET LOCAL statement_timeout = '15s'"))
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
               {"key": "mcp_deploy:" + attempt.operation_id})
    if db.scalar(_query(attempt).with_only_columns(AuditLog.id).limit(1)) is not None:
        raise DeployCommitRejected("DEPLOY_COMMIT_ALREADY_RECORDED")


def stage_deploy_commit_receipt(db: Session, attempt: DeployCommitAttempt, stream, routes, selected):
    actor_id, _, role = _validate(db, attempt)
    db.flush()
    # Read the post-effect revisions in this same transaction. Do not claim
    # that the catalog is currently unchanged when a historical receipt is read.
    if (stream.id != attempt.stream_id or not stream.enabled or stream.status != "RUNNING"
            or tuple(sorted(selected)) != attempt.selected_route_ids
            or tuple(sorted(r.id for r in routes if r.id not in selected)) != attempt.unselected_route_ids
            or {r.id for r in routes if r.enabled} != set(selected)
            or any(r.status != ("ENABLED" if r.id in selected else "DISABLED") for r in routes)):
        raise DeployCommitRejected("DEPLOY_COMMIT_EFFECT_MISMATCH")
    journal.record_audit_event(
        db, action=ACTION, entity_type="STREAM", entity_id=stream.id,
        request=attempt.request, actor_user_id=actor_id,
        details={"operation_id": attempt.operation_id,
                 "review_fingerprint": attempt.review_fingerprint, "actor_role": role,
                 "selected_route_ids": sorted(selected),
                 "unselected_route_ids": sorted(r.id for r in routes if r.id not in selected),
                 "stream_revision": as_utc(stream.updated_at).isoformat(),
                 "route_revisions": [[r.id, as_utc(r.updated_at).isoformat()]
                                     for r in sorted(routes, key=lambda row: row.id)]})


def read_deploy_commit_receipt(factory: sessionmaker, attempt: DeployCommitAttempt) -> DeployCommitReceipt | None:
    """Read historical evidence in a fresh transaction, never the staging session."""
    if not isinstance(factory, sessionmaker):
        raise DeployCommitRejected("DEPLOY_COMMIT_READ_CONTEXT_REQUIRED")
    with factory() as db:
        if db.get_bind().dialect.name != "postgresql":
            raise DeployCommitRejected("POSTGRESQL_TRANSACTION_REQUIRED")
        db.execute(text("SET TRANSACTION READ ONLY"))
        db.execute(text("SET LOCAL statement_timeout = '15s'"))
        return _read_deploy_commit_receipt(db, attempt)


def _read_deploy_commit_receipt(db: Session, attempt: DeployCommitAttempt) -> DeployCommitReceipt | None:
    actor_id, username, role = _validate(db, attempt)
    rows = db.scalars(_query(attempt).limit(2)).all()
    if not rows:
        return None
    if len(rows) != 1:
        raise DeployCommitRejected("DEPLOY_COMMIT_RECEIPT_CONFLICT")
    row = rows[0]
    meta = row.metadata_json
    if (not isinstance(meta, dict) or row.result != "success"
            or row.entity_type != "STREAM" or row.entity_id != attempt.stream_id
            or row.actor_user_id != actor_id or row.actor_username != username
            or meta.get("actor_role") != role
            or meta.get("review_fingerprint") != attempt.review_fingerprint):
        raise DeployCommitRejected("DEPLOY_COMMIT_CONTEXT_MISMATCH")
    try:
        selected = tuple(meta["selected_route_ids"])
        unselected = tuple(meta["unselected_route_ids"])
        revisions = tuple(tuple(r) for r in meta["route_revisions"])
        revision = meta["stream_revision"]
        if (not selected or any(type(r) is not int or r <= 0 for r in selected + unselected)
                or len(set(selected + unselected)) != len(selected + unselected)
                or type(revision) is not str or not revision
                or any(len(r) != 2 or type(r[0]) is not int or type(r[1]) is not str
                       or not r[1] for r in revisions)
                or len(revisions) != len(selected + unselected)
                or {r[0] for r in revisions} != set(selected + unselected)):
            raise ValueError()
        if selected != attempt.selected_route_ids or unselected != attempt.unselected_route_ids:
            raise DeployCommitRejected("DEPLOY_COMMIT_CONTEXT_MISMATCH")
        return DeployCommitReceipt(attempt.operation_id, attempt.stream_id, selected,
                                   unselected, revision, revisions)
    except DeployCommitRejected:
        raise
    except (KeyError, TypeError, ValueError):
        raise DeployCommitRejected("DEPLOY_COMMIT_RECEIPT_INVALID") from None
