"""Internal atomic persistence candidate for a disabled topology.

Not mounted or registered as an MCP operation. The trusted product caller
must establish current identity, mutation authority and explicit approval
of the exact draft before invocation. This is not an authorization layer
or a deploy/activation operation.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from fastapi import Request
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from app.config_concurrency import as_utc
from app.connectors.models import Connector
from app.destinations.models import Destination
from app.destinations.service import lock_destination_name, stage_destination_create
from app.native_mcp.configuration_review import (
    ConfigurationReview, ConfigurationImpact, build_review, read_only_review, verify_review,
)
from app.native_mcp.discovery_session import BoundDiscoverySample
from app.native_mcp.topology_plan import (
    ExistingDestination, ExistingStream, MAX_SOURCE_STREAMS, TopologyDraft, TopologyRejected,
    prepare_topology,
)
from app.routes.service import stage_route_create
from app.sources.models import Source
from app.streams.models import Stream
from app.streams.service import stage_stream_create


@dataclass(frozen=True)
class RouteReceipt:
    route_id: int
    destination_id: int
    destination_created: bool
    route_revision: datetime
    destination_revision: datetime


@dataclass(frozen=True)
class TopologyReceipt:
    stream_id: int
    stream_created: bool
    stream_revision: datetime
    routes: tuple[RouteReceipt, ...]
    # A receipt is returned only after the transaction commits.
    persisted: bool = True
    activated: bool = False
    review_fingerprint: str | None = None


def _lock_rows(db, table, ids):
    if not ids:
        return
    expected = sorted(set(ids))
    actual = db.execute(select(table.c.id).where(table.c.id.in_(expected))
                        .order_by(table.c.id).with_for_update()).scalars().all()
    if actual != expected:
        raise TopologyRejected()


def _lock_dependencies(db, draft):
    # Fixed order. Lock the referenced rows before observing the revision
    # and duplicate-collection state, then pre-acquire all new-name locks.
    # FK inserts to these locked parent rows cannot pass until commit.
    _lock_rows(db, Connector.__table__, [draft.reference.connector_id])
    _lock_rows(db, Source.__table__, [draft.reference.source_id])
    if type(draft.stream) is ExistingStream:
        _lock_rows(db, Stream.__table__, [draft.stream.stream_id])
    else:
        # Existing rows can change endpoint without touching the Source FK.
        # Protect the bounded observed collection against those concurrent
        # edits as well as new inserts blocked by the parent FK lock.
        streams = Stream.__table__
        ids = db.execute(select(streams.c.id)
                         .where(streams.c.source_id == draft.reference.source_id)
                         .order_by(streams.c.id).limit(MAX_SOURCE_STREAMS + 1)
                         .with_for_update()).scalars().all()
        if len(ids) > MAX_SOURCE_STREAMS:
            raise TopologyRejected("SOURCE_COLLECTION_REVIEW_REQUIRED")
    _lock_rows(db, Destination.__table__, [
        r.destination.destination_id for r in draft.routes
        if type(r.destination) is ExistingDestination
    ])
    for name in sorted({r.destination.name.strip().lower() for r in draft.routes
                        if type(r.destination) is not ExistingDestination}):
        lock_destination_name(db, name)


def _review_impacts(plan):
    result = [ConfigurationImpact("STREAM", plan.stream_id,
                                  "CREATE_DISABLED" if plan.stream_create is not None else "REUSE")]
    for route in plan.routes:
        result.append(ConfigurationImpact("DESTINATION", route.destination_id,
            "CREATE_DISABLED" if route.destination_create is not None else "REUSE"))
        result.append(ConfigurationImpact("ROUTE", plan.stream_id, "CREATE_DISABLED",
                                          ("destination", "name", "failure_policy")))
    return tuple(result)


def review_disabled_topology(factory: sessionmaker, draft: TopologyDraft, *, request: Request,
                             sample: BoundDiscoverySample | None = None) -> ConfigurationReview:
    if type(draft) is not TopologyDraft:
        raise TopologyRejected()
    draft = TopologyDraft.model_validate(draft.model_dump())
    def review(db):
        plan = prepare_topology(db, draft, sample=sample)
        return build_review(factory, "topology.create", draft, plan, _review_impacts(plan), request)
    return read_only_review(factory, review)


def apply_reviewed_disabled_topology(factory: sessionmaker, draft: TopologyDraft, *,
                                     request: Request, review: ConfigurationReview,
                                     sample: BoundDiscoverySample | None = None) -> TopologyReceipt:
    if type(review) is not ConfigurationReview:
        raise TopologyRejected("REVIEW_REQUIRED")
    return persist_disabled_topology(factory, draft, request=request, sample=sample, review=review)


def persist_disabled_topology(factory: sessionmaker, draft: TopologyDraft, *,
                              request: Request,
                              sample: BoundDiscoverySample | None = None,
                              review: ConfigurationReview | None = None) -> TopologyReceipt:
    """One new transaction, shared product staging, no effects on failure.

    The caller supplies the existing product audit request and an explicit
    session factory. Never install this function behind a read-only grant.
    It does not implement public approval, idempotency receipts or retry
    after unknown commit outcomes.
    """
    if (not isinstance(factory, sessionmaker) or type(draft) is not TopologyDraft
            or not isinstance(request, Request)):
        raise TopologyRejected()
    try:
        draft = TopologyDraft.model_validate(draft.model_dump())
        with factory.begin() as db:
            if db.get_bind().dialect.name != "postgresql":
                raise TopologyRejected("POSTGRESQL_TRANSACTION_REQUIRED")
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            _lock_dependencies(db, draft)
            plan = prepare_topology(db, draft, sample=sample)
            fingerprint = None
            if review is not None:
                fingerprint = verify_review(factory, review, "topology.create", draft, plan,
                                            _review_impacts(plan), request)
            if plan.stream_create is not None:
                stream = stage_stream_create(db, plan.stream_create, request)
                if stream.enabled or stream.status != "STOPPED":
                    raise TopologyRejected()
            else:
                stream = db.get(Stream, plan.stream_id)
                if stream is None:
                    raise TopologyRejected()
            routes = []
            for prepared in plan.routes:
                if prepared.destination_create is not None:
                    dest = stage_destination_create(db, prepared.destination_create, request)
                    if dest.enabled:
                        raise TopologyRejected()
                else:
                    dest = db.get(Destination, prepared.destination_id)
                    if dest is None:
                        raise TopologyRejected()
                route = stage_route_create(db, prepared.create_request(stream.id, dest.id), request)
                if route.enabled or route.status != "DISABLED":
                    raise TopologyRejected()
                routes.append(RouteReceipt(route.id, dest.id,
                    prepared.destination_create is not None,
                    as_utc(route.updated_at), as_utc(dest.updated_at)))
            receipt = TopologyReceipt(stream.id, plan.stream_create is not None,
                                      as_utc(stream.updated_at), tuple(routes), review_fingerprint=fingerprint)
        return receipt
    except TopologyRejected:
        raise
    except Exception:
        # Transaction manager has rolled back on failure. A commit transport
        # failure can still be ambiguous; no automatic retry or success claim.
        raise TopologyRejected("TOPOLOGY_PERSISTENCE_UNCONFIRMED") from None
