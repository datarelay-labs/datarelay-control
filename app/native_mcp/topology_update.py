"""Revision-bound edits of stopped, disabled HTTP topology configuration.

Internal only. No route registration, credential mutation, source changes,
Stream/Route activation or runtime execution. Explicit exclusive Destination
enablement is a separate reviewed scalar update.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal

from fastapi import Request
from pydantic import AwareDatetime, Field, field_validator, model_validator
from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import sessionmaker

from app.backfill.models import BackfillJob
from app.config_concurrency import as_utc
from app.connectors.models import Connector
from app.connectors.source_reference import (
    PositiveId, SavedHttpConnectorReference, require_current_http_reference,
)
from app.destinations.models import Destination
from app.destinations.schemas import DestinationUpdate
from app.destinations.service import lock_destination_name, stage_destination_update
from app.dynamic_routing.models import StreamDynamicRoute
from app.failover_routing.models import StreamFailoverRoute
from app.native_mcp.configuration_review import (
    ConfigurationReview, FieldChange, build_review, read_only_review, verify_review,
)
from app.native_mcp.topology_plan import (
    DraftModel, Label, MAX_DESTINATIONS, TopologyRejected, _label, _revision_matches,
)
from app.native_mcp.topology_transaction import _lock_rows
from app.quarantine.models import StreamQuarantineEvent
from app.replay.models import StreamReplayEvent
from app.routes.models import Route
from app.routes.schemas import RouteFailurePolicy, RouteUpdate
from app.routes.service import stage_route_update
from app.sources.models import Source
from app.streams.models import Stream
from app.streams.runtime_eligibility import is_stream_runtime_active
from app.streams.schemas import StreamUpdate
from app.streams.service import stage_stream_update


class StreamEdit(DraftModel):
    stream_id: PositiveId
    updated_at: AwareDatetime
    name: Label | None = None
    polling_interval: Annotated[int, Field(ge=1, le=86400)] | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value):
        return None if value is None else _label(value)


class RouteEdit(DraftModel):
    route_id: PositiveId
    updated_at: AwareDatetime
    destination_id: PositiveId
    destination_updated_at: AwareDatetime
    name: Label | None = None
    failure_policy: RouteFailurePolicy | None = None
    destination_name: Label | None = None
    destination_enabled: Literal[True] | None = None

    @field_validator("destination_enabled", mode="before")
    @classmethod
    def explicit_enable_only(cls, value):
        if value is not None and value is not True:
            raise ValueError("only explicit destination enablement is supported")
        return value

    @field_validator("name", "destination_name")
    @classmethod
    def validate_name(cls, value):
        return None if value is None else _label(value)

    @model_validator(mode="after")
    def require_change(self):
        if self.name is None and self.failure_policy is None and self.destination_name is None and self.destination_enabled is None:
            raise ValueError("explicit route or destination change required")
        return self


class TopologyUpdateDraft(DraftModel):
    reference: SavedHttpConnectorReference
    stream: StreamEdit
    routes: Annotated[tuple[RouteEdit, ...], Field(max_length=MAX_DESTINATIONS)] = ()

    @model_validator(mode="after")
    def require_changes(self):
        if self.stream.name is None and self.stream.polling_interval is None and not self.routes:
            raise ValueError("explicit changes required")
        if (len({r.route_id for r in self.routes}) != len(self.routes)
                or len({r.destination_id for r in self.routes}) != len(self.routes)):
            raise ValueError("duplicate route or destination")
        names = [r.destination_name.lower() for r in self.routes if r.destination_name is not None]
        if len(set(names)) != len(names):
            raise ValueError("duplicate requested destination name")
        return self


@dataclass(frozen=True, repr=False)
class PreparedRouteEdit:
    route_id: int
    destination_id: int
    route: RouteUpdate | None
    destination: DestinationUpdate | None


@dataclass(frozen=True, repr=False)
class PreparedTopologyUpdate:
    stream_id: int
    stream: StreamUpdate | None
    routes: tuple[PreparedRouteEdit, ...]


@dataclass(frozen=True)
class UpdatedEntity:
    entity_type: str
    entity_id: int
    updated_at: datetime
    fields: tuple[str, ...]


@dataclass(frozen=True)
class TopologyUpdateReceipt:
    stream_id: int
    changes: tuple[UpdatedEntity, ...]
    persisted: bool = True
    activated: bool = False
    review_fingerprint: str | None = None


def _draft(value):
    if type(value) is not TopologyUpdateDraft:
        raise TopologyRejected()
    return TopologyUpdateDraft.model_validate(value.model_dump())


def _changes(row, choice, fields):
    return {field: getattr(choice, field) for field in fields
            if getattr(choice, field) is not None and getattr(choice, field) != getattr(row, field)}


def _exclusive_destination(db, destination_id, route_id):
    """Do not edit a shared or dynamically referenced target."""
    r = Route.__table__
    dynamic = StreamDynamicRoute.__table__
    failover = StreamFailoverRoute.__table__
    if (db.execute(select(r.c.id).where(r.c.destination_id == destination_id,
                                       r.c.id != route_id).limit(1)).first()
            or db.execute(select(dynamic.c.id).where(dynamic.c.destination_id == destination_id)
                          .limit(1)).first()
            or db.execute(select(failover.c.id).where(or_(
                failover.c.primary_destination_id == destination_id,
                failover.c.secondary_destination_id == destination_id)).limit(1)).first()):
        raise TopologyRejected("DESTINATION_SHARED_OR_REFERENCED")


def _require_no_retained_delivery_work(db, stream_id, destination_id):
    # Existing held/replay/backfill work can have effects independent of
    # the regular polling schedule. This first enablement profile excludes
    # it rather than implicitly authorizing release or replay.
    checks = ((StreamReplayEvent, StreamReplayEvent.destination_id, destination_id),
              (StreamQuarantineEvent, StreamQuarantineEvent.stream_id, stream_id),
              (BackfillJob, BackfillJob.stream_id, stream_id))
    for model, column, value in checks:
        if db.scalar(select(model.id).where(column == value).limit(1)) is not None:
            raise TopologyRejected("DESTINATION_RETAINED_DELIVERY_WORK")


def prepare_topology_update(db, draft: TopologyUpdateDraft) -> PreparedTopologyUpdate:
    """Observe current product revisions and construct limited update schemas.

    No writes, autoflush, external call or executable approval token.
    """
    try:
        draft = _draft(draft)
        with db.no_autoflush:
            require_current_http_reference(db, draft.reference)
            s, r, d = Stream.__table__, Route.__table__, Destination.__table__
            choice = draft.stream
            stream = db.execute(select(s.c.id, s.c.connector_id, s.c.source_id, s.c.stream_type,
                                       s.c.updated_at, s.c.name, s.c.polling_interval, s.c.enabled,
                                       s.c.status).where(s.c.id == choice.stream_id)).one_or_none()
            if (not _revision_matches(stream, choice.updated_at)
                    or stream.connector_id != draft.reference.connector_id
                    or stream.source_id != draft.reference.source_id
                    or stream.stream_type != draft.reference.source_type):
                raise TopologyRejected()
            if stream.enabled or stream.status != "STOPPED":
                raise TopologyRejected("STOPPED_STREAM_REQUIRED")
            fields = _changes(stream, choice, ("name", "polling_interval"))
            stream_update = StreamUpdate(expected_updated_at=choice.updated_at, **fields) if fields else None
            edits = []
            for target in draft.routes:
                route = db.execute(select(r.c.id, r.c.stream_id, r.c.destination_id, r.c.updated_at,
                                          r.c.name, r.c.failure_policy, r.c.enabled, r.c.status)
                                   .where(r.c.id == target.route_id)).one_or_none()
                dest = db.execute(select(d.c.id, d.c.updated_at, d.c.name, d.c.enabled)
                                  .where(d.c.id == target.destination_id)).one_or_none()
                if (not _revision_matches(route, target.updated_at)
                        or not _revision_matches(dest, target.destination_updated_at)
                        or route.stream_id != stream.id or route.destination_id != dest.id):
                    raise TopologyRejected()
                if route.enabled or route.status != "DISABLED":
                    raise TopologyRejected("DISABLED_ROUTE_REQUIRED")
                route_fields = _changes(route, target, ("name", "failure_policy"))
                route_update = RouteUpdate(expected_updated_at=target.updated_at, **route_fields) if route_fields else None
                destination_fields = {}
                if target.destination_name is not None and target.destination_name != dest.name:
                    if dest.enabled:
                        raise TopologyRejected("DISABLED_DESTINATION_REQUIRED")
                    if db.execute(select(d.c.id).where(d.c.id != dest.id,
                        func.lower(func.trim(d.c.name)) == target.destination_name.lower()).limit(1)).first():
                        raise TopologyRejected("DESTINATION_NAME_EXISTS")
                    destination_fields["name"] = target.destination_name
                if target.destination_enabled is True and not dest.enabled:
                    _require_no_retained_delivery_work(db, stream.id, dest.id)
                    destination_fields["enabled"] = True
                if destination_fields:
                    _exclusive_destination(db, dest.id, route.id)
                destination_update = DestinationUpdate(expected_updated_at=target.destination_updated_at,
                    **destination_fields) if destination_fields else None
                if route_update or destination_update:
                    edits.append(PreparedRouteEdit(route.id, dest.id, route_update, destination_update))
            if stream_update is None and not edits:
                raise TopologyRejected("NO_CONFIGURATION_CHANGE")
            require_current_http_reference(db, draft.reference)
            return PreparedTopologyUpdate(stream.id, stream_update, tuple(edits))
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected() from None


def _field_diff(db, plan):
    result = []
    def append(kind, table, entity_id, payload):
        if payload is None:
            return
        values = payload.model_dump(exclude_unset=True, exclude={"expected_updated_at"})
        names = sorted(values)
        if not names or any(n not in {"name", "polling_interval", "failure_policy", "enabled"} for n in names):
            raise TopologyRejected("REVIEW_INVALID")
        row = db.execute(select(*(table.c[n] for n in names)).where(
            table.c.id == entity_id)).one()
        for n, before in zip(names, row):
            after = values[n]
            if (before is not None and type(before) not in (str, int, bool)
                    or type(after) not in (str, int, bool)):
                raise TopologyRejected("REVIEW_INVALID")
            result.append(FieldChange(kind, entity_id, n, before, after))
    append("STREAM", Stream.__table__, plan.stream_id, plan.stream)
    for edit in plan.routes:
        append("DESTINATION", Destination.__table__, edit.destination_id, edit.destination)
        append("ROUTE", Route.__table__, edit.route_id, edit.route)
    return tuple(result)


def review_topology_update(factory: sessionmaker, draft: TopologyUpdateDraft, *,
                           request: Request) -> ConfigurationReview:
    """Exact internal dry run. The returned review confers no permission."""
    draft = _draft(draft)
    def review(db):
        plan = prepare_topology_update(db, draft)
        return build_review(factory, "topology.update", draft, plan, _field_diff(db, plan), request)
    return read_only_review(factory, review)


def apply_reviewed_topology_update(factory: sessionmaker, draft: TopologyUpdateDraft, *,
                                   review: ConfigurationReview, request: Request) -> TopologyUpdateReceipt:
    """Trusted caller supplies the exact reviewed draft after approval."""
    if type(review) is not ConfigurationReview:
        raise TopologyRejected("REVIEW_REQUIRED")
    return persist_topology_update(factory, draft, request=request, review=review)


def _receipt(kind, row, payload):
    return UpdatedEntity(kind, row.id, as_utc(row.updated_at),
                         tuple(sorted(payload.model_fields_set - {"expected_updated_at"})))


def persist_topology_update(factory: sessionmaker, draft: TopologyUpdateDraft, *,
                            request: Request, review: ConfigurationReview | None = None) -> TopologyUpdateReceipt:
    """Trusted caller only; revalidate under locks and commit all or none."""
    if not isinstance(factory, sessionmaker) or not isinstance(request, Request):
        raise TopologyRejected()
    try:
        draft = _draft(draft)
        with factory.begin() as db:
            if db.get_bind().dialect.name != "postgresql":
                raise TopologyRejected("POSTGRESQL_TRANSACTION_REQUIRED")
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            _lock_rows(db, Connector.__table__, [draft.reference.connector_id])
            _lock_rows(db, Source.__table__, [draft.reference.source_id])
            _lock_rows(db, Stream.__table__, [draft.stream.stream_id])
            _lock_rows(db, Destination.__table__, [r.destination_id for r in draft.routes])
            _lock_rows(db, Route.__table__, [r.route_id for r in draft.routes])
            for name in sorted({r.destination_name.lower() for r in draft.routes
                                if r.destination_name is not None}):
                lock_destination_name(db, name)
            plan = prepare_topology_update(db, draft)
            if is_stream_runtime_active(enabled=False, status="STOPPED", stream_id=plan.stream_id):
                raise TopologyRejected("STREAM_RUNTIME_OWNER_ACTIVE")
            if any(edit.destination is not None and edit.destination.enabled is True
                   for edit in plan.routes) and review is None:
                raise TopologyRejected("DESTINATION_ENABLE_REVIEW_REQUIRED")
            fingerprint = None
            if review is not None:
                fingerprint = verify_review(factory, review, "topology.update", draft, plan,
                                            _field_diff(db, plan), request)
            changed = []
            if plan.stream is not None:
                row = stage_stream_update(db, plan.stream_id, plan.stream, request)
                changed.append(_receipt("STREAM", row, plan.stream))
            for edit in plan.routes:
                if edit.destination is not None:
                    row = stage_destination_update(db, edit.destination_id, edit.destination, request)
                    changed.append(_receipt("DESTINATION", row, edit.destination))
                if edit.route is not None:
                    row = stage_route_update(db, edit.route_id, edit.route, request)
                    changed.append(_receipt("ROUTE", row, edit.route))
            receipt = TopologyUpdateReceipt(plan.stream_id, tuple(changed), review_fingerprint=fingerprint)
        return receipt
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("TOPOLOGY_UPDATE_UNCONFIRMED") from None
