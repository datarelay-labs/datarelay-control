"""Internal reviewed synthetic delivery candidate, restricted to owned fixtures.

No public dispatch, egress authorization or production destination send.
The trusted test caller supplies its own literal loopback receiver binding.
"""
from dataclasses import dataclass, field
from threading import Lock
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Request
from pydantic import AwareDatetime, Field
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from app.config_concurrency import as_utc
from app.connectors.source_reference import PositiveId
from app.destinations.config_validation import validate_destination_config
from app.destinations.models import Destination
from app.destinations.test_delivery_service import run_bounded_destination_test_delivery
from app.native_mcp.configuration_review import (
    ConfigurationImpact, ConfigurationReview, build_review, read_only_review, verify_review,
)
from app.native_mcp.topology_plan import DraftModel, TopologyRejected
from app.platform_admin import journal
from app.runtime.errors import DestinationSendError


class TestDeliveryDraft(DraftModel):
    destination_id: PositiveId
    destination_updated_at: AwareDatetime
    count: Annotated[int, Field(ge=1, le=10)]


@dataclass(frozen=True)
class OwnedFixtureReceiver:
    """Trusted fixture binding, never a public request or egress grant."""
    destination_type: Literal["SYSLOG_TCP", "SYSLOG_UDP"]
    port: int


@dataclass(repr=False)
class ReviewedFixtureDelivery:
    review: ConfigurationReview
    _receiver: OwnedFixtureReceiver
    _attempt_id: str = field(default_factory=lambda: uuid4().hex)
    _used: bool = False
    _lock: Lock = field(default_factory=Lock)

    def reserve(self):
        with self._lock:
            if self._used:
                raise TopologyRejected("TEST_DELIVERY_ATTEMPT_ALREADY_USED")
            self._used = True


@dataclass(frozen=True)
class TestDeliveryReceipt:
    destination_id: int
    requested_count: int
    attempt_id: str
    review_fingerprint: str
    send_status: Literal["ADAPTER_COMPLETED", "SEND_UNCONFIRMED"]
    test_delivery_id: str | None
    receiver_confirmed: bool = False
    checkpoint_advanced: bool = False
    activated: bool = False


def _draft(draft):
    if type(draft) is not TestDeliveryDraft:
        raise TopologyRejected()
    return TestDeliveryDraft.model_validate(draft.model_dump())


def _prepare(db, draft, receiver, *, lock=False):
    if (type(receiver) is not OwnedFixtureReceiver
            or receiver.destination_type not in ("SYSLOG_TCP", "SYSLOG_UDP")
            or type(receiver.port) is not int or not 1024 <= receiver.port <= 65535):
        raise TopologyRejected("OWNED_FIXTURE_RECEIVER_REQUIRED")
    stmt = select(Destination).where(Destination.id == draft.destination_id)
    if lock:
        stmt = stmt.with_for_update()
    row = db.execute(stmt).scalar_one_or_none()
    if row is None or row.updated_at is None or as_utc(row.updated_at) != as_utc(draft.destination_updated_at):
        raise TopologyRejected("TEST_DELIVERY_REVISION_STALE")
    if not row.enabled:
        raise TopologyRejected("TEST_DELIVERY_DESTINATION_DISABLED")
    # Exact saved fixture target and restricted config: no DNS, proxy, credential,
    # formatter, pacing or retry override and no arbitrary payload.
    cfg = row.config_json
    if (row.destination_type != receiver.destination_type
            or type(cfg) is not dict
            or set(cfg) != {"host", "port", "timeout_seconds"}
            or cfg["host"] != "127.0.0.1"
            or type(cfg["port"]) is not int or cfg["port"] != receiver.port
            or type(cfg["timeout_seconds"]) not in (int, float)
            or not 0.1 <= cfg["timeout_seconds"] <= 2
            or row.rate_limit_json):
        raise TopologyRejected("OWNED_FIXTURE_RECEIVER_REQUIRED")
    validate_destination_config(row.destination_type, cfg)
    prepared = {"destination_id": row.id, "destination_type": row.destination_type,
                "config": dict(cfg), "enabled": True, "count": draft.count}
    impacts = (ConfigurationImpact("DESTINATION", row.id, "SEND_SYNTHETIC_TEST",
                                   (str(draft.count),)),)
    return row, prepared, impacts


def review_fixture_delivery(factory: sessionmaker, draft: TestDeliveryDraft, *,
                            request: Request, receiver: OwnedFixtureReceiver):
    draft = _draft(draft)
    def read(db):
        _, prepared, impacts = _prepare(db, draft, receiver)
        return ReviewedFixtureDelivery(build_review(factory, "fixture.test_delivery",
            draft, prepared, impacts, request), receiver)
    return read_only_review(factory, read)


def send_reviewed_fixture(factory: sessionmaker, draft: TestDeliveryDraft, *,
                          request: Request, attempt: ReviewedFixtureDelivery,
                          receiver: OwnedFixtureReceiver) -> TestDeliveryReceipt:
    """One in-process attempt, never auto retry an uncertain effect.

    The caller owns the actual isolated receiver and approval of the effect.
    No durable replay protection or receiver attestation is implied.
    """
    if (not isinstance(factory, sessionmaker) or type(attempt) is not ReviewedFixtureDelivery
            or type(receiver) is not OwnedFixtureReceiver or receiver != attempt._receiver):
        raise TopologyRejected("REVIEW_CONTEXT_MISMATCH")
    draft = _draft(draft)
    try:
        with factory.begin() as db:
            if db.get_bind().dialect.name != "postgresql":
                raise TopologyRejected("POSTGRESQL_TRANSACTION_REQUIRED")
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            row, prepared, impacts = _prepare(db, draft, receiver, lock=True)
            fingerprint = verify_review(factory, attempt.review, "fixture.test_delivery",
                                        draft, prepared, impacts, request)
            attempt.reserve()
            test_id = None
            status = "SEND_UNCONFIRMED"
            try:
                result = run_bounded_destination_test_delivery(row, count=draft.count)
                if result.get("success") is True and result.get("logical_event_count") == draft.count:
                    test_id = result["test_delivery_id"]
                    status = "ADAPTER_COMPLETED"
            except DestinationSendError:
                pass
            # Never claim receiver ingestion based on a socket send.
            journal.record_audit_event(db,
                action=("DESTINATION_TEST_DELIVERY_SENT" if status == "ADAPTER_COMPLETED"
                        else "DESTINATION_TEST_DELIVERY_FAILED"),
                entity_type="DESTINATION", entity_id=row.id, request=request,
                result="success" if status == "ADAPTER_COMPLETED" else "failure",
                details={"destination_type": row.destination_type,
                         "logical_event_count": draft.count, "attempt_id": attempt._attempt_id,
                         "test_delivery_id": test_id, "review_fingerprint": fingerprint})
            receipt = TestDeliveryReceipt(row.id, draft.count, attempt._attempt_id,
                                          fingerprint, status, test_id)
        return receipt
    except TopologyRejected:
        raise
    except Exception:
        # Send may already have happened; a failed audit/commit is not retryable.
        raise TopologyRejected("TEST_DELIVERY_OUTCOME_UNCONFIRMED") from None
