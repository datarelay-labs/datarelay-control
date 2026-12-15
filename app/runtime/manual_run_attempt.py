"""Internal Run Now reservation and exact lifecycle evidence.

No public endpoint or authorization grant. The trusted caller must approve
the exact reviewed intent and retain its operation identity across retries.
"""
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from fastapi import Request
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.audit.models import AuditLog
from app.audit.service import audit_actor_from_request
from app.logs.models import DeliveryLog
from app.platform_admin import journal

RESERVED = "MCP_RUN_NOW_RESERVED"


class ManualRunRejected(ValueError):
    pass


@dataclass(frozen=True, repr=False)
class ManualRunAttempt:
    stream_id: int
    run_id: str
    review_fingerprint: str
    request: Request = field(repr=False)
    _identity: tuple[int, str, str] = field(init=False, repr=False)

    def __post_init__(self):
        if type(self.stream_id) is not int or self.stream_id <= 0:
            raise ManualRunRejected("RUN_NOW_ATTEMPT_INVALID")
        try:
            if type(self.run_id) is not str or str(UUID(self.run_id)) != self.run_id:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ManualRunRejected("RUN_NOW_ATTEMPT_INVALID") from None
        digest = self.review_fingerprint
        if type(digest) is not str or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ManualRunRejected("RUN_NOW_ATTEMPT_INVALID")
        object.__setattr__(self, '_identity', self._current_actor())

    def _current_actor(self):
        if not isinstance(self.request, Request):
            raise ManualRunRejected("RUN_NOW_ACTOR_REQUIRED")
        actor = audit_actor_from_request(self.request)
        ctx = getattr(self.request.state, "auth", None)
        if (type(actor.actor_user_id) is not int or actor.actor_user_id <= 0
                or not actor.actor_username or not isinstance(getattr(ctx, "role", None), str)):
            raise ManualRunRejected("RUN_NOW_ACTOR_REQUIRED")
        return actor.actor_user_id, actor.actor_username, ctx.role

    def actor(self):
        if self._current_actor() != self._identity:
            raise ManualRunRejected("RUN_NOW_ATTEMPT_CONTEXT_MISMATCH")
        return self._identity


def _reservations(db: Session, run_id: str):
    return select(AuditLog).where(
        AuditLog.action == RESERVED,
        AuditLog.metadata_json["runtime_run_id"].astext == run_id,
    )


def stage_manual_run_reservation(db: Session, attempt: ManualRunAttempt) -> None:
    """Stage a reservation in a short transaction committed before runtime entry."""
    if type(attempt) is not ManualRunAttempt or db.get_bind().dialect.name != "postgresql":
        raise ManualRunRejected("RUN_NOW_RESERVATION_REQUIRED")
    actor_id, _, role = attempt.actor()
    db.execute(text("SET LOCAL lock_timeout = '5s'"))
    db.execute(text("SET LOCAL statement_timeout = '15s'"))
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
               {"key": "mcp_run_now:" + attempt.run_id})
    if (db.scalar(_reservations(db, attempt.run_id).with_only_columns(AuditLog.id).limit(1)) is not None
            or db.scalar(select(DeliveryLog.id).where(DeliveryLog.run_id == attempt.run_id).limit(1)) is not None):
        raise ManualRunRejected("RUN_NOW_ATTEMPT_ALREADY_USED")
    journal.record_audit_event(
        db, action=RESERVED, entity_type="STREAM", entity_id=attempt.stream_id,
        request=attempt.request, actor_user_id=actor_id,
        details={"runtime_run_id": attempt.run_id, "review_fingerprint": attempt.review_fingerprint,
                 "actor_role": role})


@dataclass(frozen=True)
class ManualRunEvidence:
    run_id: str
    state: Literal["NOT_RECORDED", "OUTCOME_UNCONFIRMED", "RUNTIME_COMPLETED"]
    started: bool = False
    failure_recorded: bool = False
    checkpoint_updated: bool | None = None
    delivered_events: int | None = None
    failed_events: int | None = None
    retry_pending: bool | None = None
    receiver_confirmed: bool = False


def read_manual_run_evidence(db: Session, attempt: ManualRunAttempt) -> ManualRunEvidence:
    """Read only exact persisted lifecycle evidence, never authorize a replay.

    The reservation alone cannot distinguish pre-dispatch death from a
    delivery whose completion was not committed. Failed runtime evidence
    is likewise not proof that the receiver saw nothing.
    """
    if type(attempt) is not ManualRunAttempt or db.get_bind().dialect.name != "postgresql":
        raise ManualRunRejected("RUN_NOW_RESERVATION_REQUIRED")
    actor_id, username, role = attempt.actor()
    rows = db.scalars(_reservations(db, attempt.run_id).limit(2)).all()
    if not rows:
        # A missing reservation is not permission to reuse an ID already
        # evidenced by runtime logs; without actor binding do not disclose it.
        if db.scalar(select(DeliveryLog.id).where(DeliveryLog.run_id == attempt.run_id).limit(1)) is not None:
            raise ManualRunRejected("RUN_NOW_RESERVATION_CONTEXT_UNAVAILABLE")
        return ManualRunEvidence(attempt.run_id, "NOT_RECORDED")
    if len(rows) != 1:
        raise ManualRunRejected("RUN_NOW_RESERVATION_CONFLICT")
    row = rows[0]
    if (row.entity_type != "STREAM" or row.entity_id != attempt.stream_id
            or row.actor_user_id != actor_id or row.actor_username != username
            or row.metadata_json.get("actor_role") != role
            or row.metadata_json.get("review_fingerprint") != attempt.review_fingerprint):
        raise ManualRunRejected("RUN_NOW_ATTEMPT_CONTEXT_MISMATCH")
    lifecycle = db.scalars(select(DeliveryLog).where(
        DeliveryLog.stream_id == attempt.stream_id, DeliveryLog.run_id == attempt.run_id,
        DeliveryLog.stage.in_(("run_started", "run_complete", "run_failed")),
    ).limit(4)).all()
    started = sum(r.stage == "run_started" for r in lifecycle)
    completed = [r for r in lifecycle if r.stage == "run_complete"]
    failed = any(r.stage == "run_failed" for r in lifecycle)
    if started != 1 or len(completed) != 1 or failed or len(lifecycle) != 2:
        return ManualRunEvidence(attempt.run_id, "OUTCOME_UNCONFIRMED", bool(started), failed)
    payload = completed[0].payload_sample
    if not isinstance(payload, dict):
        payload = {}
    def count(key):
        value = payload.get(key)
        return value if type(value) is int and value >= 0 else None
    def flag(key):
        value = payload.get(key)
        return value if type(value) is bool else None
    return ManualRunEvidence(
        attempt.run_id, "RUNTIME_COMPLETED", True,
        checkpoint_updated=flag("checkpoint_updated"),
        delivered_events=count("delivered_events"), failed_events=count("failed_events"),
        retry_pending=flag("retry_pending"))
