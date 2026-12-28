"""Internal reviewed synthetic delivery candidate, restricted to owned fixtures.

No public dispatch, egress authorization or production destination send.
The trusted test caller supplies its own literal loopback UDP/TCP receiver binding.
"""
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import sha256
import json
import socket
from time import monotonic
from threading import Lock
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import Request
from pydantic import AwareDatetime, Field
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from app.audit.models import AuditLog
from app.config_concurrency import as_utc
from app.connectors.source_reference import PositiveId
from app.destinations.config_validation import validate_destination_config
from app.destinations.models import Destination
from app.destinations.test_delivery_service import run_bounded_destination_test_delivery
from app.native_mcp.configuration_review import (
    ConfigurationImpact, ConfigurationReview, _actor, _canonical, build_review, read_only_review, verify_review,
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
                            request: Request, receiver: OwnedFixtureReceiver,
                            attempt_id: str | None = None):
    draft = _draft(draft)
    if attempt_id is not None and (type(attempt_id) is not str or len(attempt_id) != 32
                                   or any(c not in '0123456789abcdef' for c in attempt_id)):
        raise TopologyRejected("TEST_DELIVERY_ATTEMPT_INVALID")
    def read(db):
        _, prepared, impacts = _prepare(db, draft, receiver)
        return ReviewedFixtureDelivery(build_review(factory, "fixture.test_delivery",
            draft, prepared, impacts, request), receiver, attempt_id or uuid4().hex)
    return read_only_review(factory, read)


def send_reviewed_fixture(factory: sessionmaker, draft: TestDeliveryDraft, *,
                          request: Request, attempt: ReviewedFixtureDelivery,
                          receiver: OwnedFixtureReceiver) -> TestDeliveryReceipt:
    """Reserve durably before I/O; never automatically retry uncertain effects.

    The trusted caller must retain the same attempt ID across retries.
    Audit retention bounds replay protection; no public authorization is implied.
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
            # Same operation-key serialization as the product import apply path.
            db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                       {"key": "mcp_fixture_delivery:" + attempt._attempt_id})
            prior = db.scalar(select(AuditLog.id).where(
                AuditLog.action.in_(("MCP_TEST_DELIVERY_RESERVED", "DESTINATION_TEST_DELIVERY_SENT",
                                     "DESTINATION_TEST_DELIVERY_FAILED")),
                AuditLog.metadata_json["attempt_id"].astext == attempt._attempt_id,
            ).limit(1))
            if prior is not None:
                raise TopologyRejected("TEST_DELIVERY_ATTEMPT_ALREADY_USED")
            attempt.reserve()
            journal.record_audit_event(db, action="MCP_TEST_DELIVERY_RESERVED",
                entity_type="DESTINATION", entity_id=row.id, request=request,
                details={"attempt_id": attempt._attempt_id,
                         "review_fingerprint": fingerprint, "draft_digest": sha256(_canonical(draft)).hexdigest(),
                         "actor_role": _actor(request)[2]})
        # Reservation is committed. Recheck the configuration in the existing
        # sender transaction; even rejection here consumes the attempt.
        with factory.begin() as db:
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            row, prepared, impacts = _prepare(db, draft, receiver, lock=True)
            verify_review(factory, attempt.review, "fixture.test_delivery",
                          draft, prepared, impacts, request)
            test_id = None
            status = "SEND_UNCONFIRMED"
            try:
                result = run_bounded_destination_test_delivery(row, count=draft.count,
                                                               test_delivery_id=attempt._attempt_id)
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
                         "test_delivery_id": test_id, "review_fingerprint": fingerprint,
                         "draft_digest": sha256(_canonical(draft)).hexdigest(), "actor_role": _actor(request)[2]})
            receipt = TestDeliveryReceipt(row.id, draft.count, attempt._attempt_id,
                                          fingerprint, status, test_id)
        return receipt
    except TopologyRejected:
        raise
    except Exception:
        # Send may already have happened; a failed audit/commit is not retryable.
        raise TopologyRejected("TEST_DELIVERY_OUTCOME_UNCONFIRMED") from None


def read_fixture_delivery_outcome(factory: sessionmaker, attempt: ReviewedFixtureDelivery, *,
                                  request: Request) -> Literal["NOT_RECORDED", "ADAPTER_COMPLETED", "SEND_UNCONFIRMED"]:
    """Read persisted adapter evidence, not receiver ingestion or retry authority."""
    from app.native_mcp.configuration_review import _actor

    if (type(attempt) is not ReviewedFixtureDelivery or attempt.review._factory is not factory
            or attempt.review._actor != _actor(request)):
        raise TopologyRejected("REVIEW_CONTEXT_MISMATCH")

    def read(db):
        rows = db.scalars(select(AuditLog).where(
            AuditLog.action.in_(("MCP_TEST_DELIVERY_RESERVED", "DESTINATION_TEST_DELIVERY_SENT",
                                 "DESTINATION_TEST_DELIVERY_FAILED")),
            AuditLog.metadata_json["attempt_id"].astext == attempt._attempt_id,
        ).limit(3)).all()
        if not rows:
            return "NOT_RECORDED"
        if any(row.actor_user_id != attempt.review._actor[0]
               or row.metadata_json.get("review_fingerprint") != attempt.review.fingerprint
               for row in rows):
            raise TopologyRejected("REVIEW_CONTEXT_MISMATCH")
        actions = sorted(row.action for row in rows)
        if actions == ["DESTINATION_TEST_DELIVERY_SENT", "MCP_TEST_DELIVERY_RESERVED"]:
            return "ADAPTER_COMPLETED"
        # Failure, orphan reservation and inconsistent evidence are never
        # proof that no data reached the receiver.
        return "SEND_UNCONFIRMED"

    return read_only_review(factory, read)

@dataclass(frozen=True, repr=False)
class ObservedFixtureReceipt:
    destination_id: int
    destination_updated_at: datetime
    receiver_port: int
    attempt_id: str
    review_fingerprint: str
    count: int
    wire_digest: str
    actor: tuple
    _expires_at: float
    receiver_confirmed: bool = True
    destination_type: str = "SYSLOG_UDP"


def _check_observed_adapter_receipt(db, draft, attempt_id, fingerprint, actor):
    rows = db.scalars(select(AuditLog).where(
        AuditLog.action.in_(("MCP_TEST_DELIVERY_RESERVED","DESTINATION_TEST_DELIVERY_SENT",
                             "DESTINATION_TEST_DELIVERY_FAILED")),
        AuditLog.metadata_json["attempt_id"].astext == attempt_id).limit(3)).all()
    if sorted(r.action for r in rows) != ["DESTINATION_TEST_DELIVERY_SENT","MCP_TEST_DELIVERY_RESERVED"]:
        raise TopologyRejected("RECEIVER_ADAPTER_EVIDENCE_INCOMPLETE")
    for row in rows:
        meta = row.metadata_json
        if (row.entity_type != "DESTINATION" or row.entity_id != draft.destination_id
                or row.actor_user_id != actor[0] or row.actor_username != actor[1]
                or row.result != "success" or not isinstance(meta, dict)
                or meta.get("actor_role") != actor[2]
                or meta.get("review_fingerprint") != fingerprint
                or meta.get("draft_digest") != sha256(_canonical(draft)).hexdigest()):
            raise TopologyRejected("RECEIVER_ADAPTER_CONTEXT_MISMATCH")
        if row.action == "DESTINATION_TEST_DELIVERY_SENT" and (
                meta.get("test_delivery_id") != attempt_id or meta.get("logical_event_count") != draft.count):
            raise TopologyRejected("RECEIVER_ADAPTER_CONTEXT_MISMATCH")


def require_owned_receiver_socket(receiver, sock):
    """Validate the host-owned actual listener without binding a new socket."""
    try:
        expected=socket.SOCK_DGRAM if receiver.destination_type=="SYSLOG_UDP" else socket.SOCK_STREAM
        if (receiver.destination_type not in {"SYSLOG_UDP","SYSLOG_TCP"}
                or type(sock) is not socket.socket or sock.fileno()<0
                or sock.family!=socket.AF_INET or sock.type!=expected
                or sock.getsockname()!=("127.0.0.1",receiver.port)
                or expected==socket.SOCK_STREAM and not sock.getsockopt(socket.SOL_SOCKET,socket.SO_ACCEPTCONN)):
            raise TopologyRejected("OWNED_RECEIVER_CONTEXT_REQUIRED")
    except (OSError,ValueError,AttributeError):
        raise TopologyRejected("OWNED_RECEIVER_CONTEXT_REQUIRED") from None


def receive_owned_syslog_packets(receiver, sock, count, *, timeout=2):
    """Read bounded datagrams or newline-framed TCP messages from owned listener.

    Close only accepted TCP connections, never the host's listening socket.
    The existing product connection pool detects receiver EOF on reuse.
    """
    require_owned_receiver_socket(receiver,sock)
    if type(count) is not int or not 1<=count<=100:
        raise TopologyRejected("RECEIVER_OBSERVATION_INVALID")
    deadline=monotonic()+timeout
    original_timeout=sock.gettimeout()
    conn=None
    try:
        if receiver.destination_type=="SYSLOG_UDP":
            for _ in range(count):
                remaining=deadline-monotonic()
                if remaining<=0:
                    raise TopologyRejected("RECEIVER_OBSERVATION_INCOMPLETE")
                sock.settimeout(remaining)
                packet,address=sock.recvfrom(16385)
                if address[0]!="127.0.0.1" or len(packet)>16384:
                    raise TopologyRejected("RECEIVER_OBSERVATION_INVALID")
                yield packet
        else:
            # Product legacy TCP adapter sends newline-delimited JSON.
            # The bounded test service admits only that exact format.
            pending=bytearray()
            sock.settimeout(max(0.001,deadline-monotonic()))
            conn,address=sock.accept()
            if address[0]!="127.0.0.1":
                raise TopologyRejected("RECEIVER_OBSERVATION_INVALID")
            for _ in range(count):
                while b"\n" not in pending:
                    remaining=deadline-monotonic()
                    if remaining<=0 or len(pending)>16384:
                        raise TopologyRejected("RECEIVER_OBSERVATION_INCOMPLETE")
                    conn.settimeout(remaining)
                    chunk=conn.recv(4096)
                    if not chunk:
                        raise TopologyRejected("RECEIVER_OBSERVATION_INCOMPLETE")
                    pending.extend(chunk)
                line,_,rest=pending.partition(b"\n")
                pending=bytearray(rest)
                if not line or len(line)>16384:
                    raise TopologyRejected("RECEIVER_OBSERVATION_INVALID")
                yield bytes(line)
            if pending:
                raise TopologyRejected("RECEIVER_OBSERVATION_MISMATCH")
    except OSError:
        raise TopologyRejected("RECEIVER_OBSERVATION_UNCONFIRMED") from None
    finally:
        if conn is not None:
            conn.close()
        sock.settimeout(original_timeout)


def observe_owned_syslog_receipt(factory, draft, attempt, receipt, receiver_socket, *, request):
    """Observe exact synthetic events from a trusted host's bound receiver.

    Not a general external SIEM ingestion claim. No caller-provided message
    body or success boolean accepted, no receiver is bound by this function.
    The socket is owned by the host before the approved test send.
    """
    draft = _draft(draft)
    actor = _actor(request)
    if (type(attempt) is not ReviewedFixtureDelivery or attempt.review._factory is not factory
            or attempt.review._actor != actor or type(receipt) is not TestDeliveryReceipt
            or receipt.destination_id != draft.destination_id or receipt.requested_count != draft.count
            or receipt.attempt_id != attempt._attempt_id or receipt.test_delivery_id != receipt.attempt_id
            or receipt.review_fingerprint != attempt.review.fingerprint
            or receipt.send_status != "ADAPTER_COMPLETED"):
        raise TopologyRejected("OWNED_RECEIVER_CONTEXT_REQUIRED")
    require_owned_receiver_socket(attempt._receiver,receiver_socket)

    def check(db):
        _prepare(db, draft, attempt._receiver)
        _check_observed_adapter_receipt(db, draft, receipt.attempt_id, receipt.review_fingerprint, actor)
    read_only_review(factory, check)
    seen = {}
    packets = receive_owned_syslog_packets(attempt._receiver,receiver_socket,draft.count)
    try:
        for packet in packets:
            event = json.loads(packet[packet.index(b"{"):])
            seq = event.get("sequence")
            if (type(event) is not dict or type(seq) is not int or not 1 <= seq <= draft.count
                    or seq in seen or event.get("datarelay_test_delivery") is not True
                    or event.get("test_delivery_id") != receipt.attempt_id
                    or event.get("event_id") != f"datarelay-test-{receipt.attempt_id}-{seq:03d}"
                    or type(event.get("total")) is not int or event["total"] != draft.count
                    or event.get("message") != "DataRelay bounded test delivery"):
                raise TopologyRejected("RECEIVER_OBSERVATION_MISMATCH")
            seen[seq] = sha256(packet).hexdigest()
    except (OSError, ValueError, TypeError, AttributeError):
        raise TopologyRejected("RECEIVER_OBSERVATION_UNCONFIRMED") from None
    finally:
        packets.close()
    read_only_review(factory, check)
    return ObservedFixtureReceipt(draft.destination_id, draft.destination_updated_at, attempt._receiver.port,
        receipt.attempt_id, receipt.review_fingerprint, draft.count,
        sha256(_canonical([seen[i] for i in sorted(seen)])).hexdigest(), actor, monotonic()+120,
        destination_type=attempt._receiver.destination_type)


def observe_owned_udp_receipt(factory,draft,attempt,receipt,receiver_socket,*,request):
    if type(attempt) is not ReviewedFixtureDelivery or attempt._receiver.destination_type!="SYSLOG_UDP":
        raise TopologyRejected("OWNED_UDP_RECEIVER_CONTEXT_REQUIRED")
    return observe_owned_syslog_receipt(factory,draft,attempt,receipt,receiver_socket,request=request)


def verify_observed_fixture_receipt(db, proof, *, destination_id, destination_updated_at, actor):
    if (type(proof) is not ObservedFixtureReceipt or proof.actor != actor
            or monotonic() >= proof._expires_at or proof.destination_id != destination_id
            or proof.destination_updated_at != destination_updated_at):
        raise TopologyRejected("RECEIVER_OBSERVATION_STALE")
    draft = TestDeliveryDraft(destination_id=destination_id,
        destination_updated_at=destination_updated_at,count=proof.count)
    dest = db.get(Destination, destination_id)
    if dest is None or not dest.enabled or dest.destination_type != proof.destination_type:
        raise TopologyRejected("RECEIVER_OBSERVATION_STALE")
    port = (dest.config_json or {}).get("port")
    if port != proof.receiver_port:
        raise TopologyRejected("RECEIVER_OBSERVATION_STALE")
    _prepare(db,draft,OwnedFixtureReceiver(proof.destination_type,port))
    _check_observed_adapter_receipt(db,draft,proof.attempt_id,proof.review_fingerprint,actor)
    return proof
