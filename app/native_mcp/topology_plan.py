"""Internal, non-executing Stream/Destination/Route configuration planner.

Uses product schemas and destination validation; no DB writes, probes,
delivery, checkpoint changes, or authorization. A later apply service must
revalidate all dependencies and use the product mutation boundary.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, func

from app.config_concurrency import as_utc
from app.connectors.source_reference import (
    PositiveId, SavedHttpConnectorReference, require_current_http_reference,
    valid_discovery_path,
)
from app.destinations.config_validation import validate_destination_config
from app.destinations.models import Destination
from app.destinations.schemas import DestinationCreate
from app.native_mcp.discovery_analysis import RecordSelection
from app.native_mcp.discovery_session import (
    BoundDiscoverySample, EventCheckpointChoice, confirm_event_checkpoint,
)
from app.routes.models import Route
from app.routes.schemas import RouteCreate, RouteFailurePolicy
from app.streams.models import Stream
from app.streams.schemas import StreamCreate

MAX_DESTINATIONS = 16
MAX_SOURCE_STREAMS = 256


class TopologyRejected(ValueError):
    def __init__(self, code="TOPOLOGY_INVALID_OR_STALE"):
        super().__init__(code)
        self.code = code


class DraftModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


Label = Annotated[str, Field(min_length=1, max_length=255)]


def _label(value):
    if not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("invalid label")
    return value.strip()


class ExistingStream(DraftModel):
    mode: Literal["reuse"] = "reuse"
    stream_id: PositiveId
    updated_at: AwareDatetime


class NewStream(DraftModel):
    mode: Literal["create"] = "create"
    name: Label
    polling_interval: Annotated[int, Field(ge=1, le=86400)]
    selection: RecordSelection
    checkpoint: EventCheckpointChoice | None = None

    _name = field_validator("name")(_label)


class ExistingDestination(DraftModel):
    mode: Literal["reuse"] = "reuse"
    destination_id: PositiveId
    updated_at: AwareDatetime


class NewSyslogDestination(DraftModel):
    mode: Literal["syslog"] = "syslog"
    name: Label
    destination_type: Literal["SYSLOG_UDP", "SYSLOG_TCP", "SYSLOG_TLS"]
    host: Annotated[str, Field(min_length=1, max_length=253)]
    port: Annotated[int, Field(ge=1, le=65535)]
    timeout_seconds: Annotated[float, Field(ge=0.1, le=2)] | None = None

    _name = field_validator("name")(_label)


class NewWebhookDestination(DraftModel):
    mode: Literal["webhook"] = "webhook"
    name: Label
    url: Annotated[str, Field(min_length=1, max_length=2048)]
    payload_mode: Literal["SINGLE_EVENT_OBJECT", "BATCH_JSON_ARRAY"] = "SINGLE_EVENT_OBJECT"

    _name = field_validator("name")(_label)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value):
        if any(ord(c) < 33 or ord(c) == 127 for c in value) or "\\" in value:
            raise ValueError("invalid webhook URL")
        parts = urlsplit(value)
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                or parts.password is not None or "?" in value or "#" in value
                or "%" in parts.netloc):
            raise ValueError("HTTPS URL without credentials, query or fragment required")
        _ = parts.port
        return value


DestinationChoice = Annotated[
    ExistingDestination | NewSyslogDestination | NewWebhookDestination,
    Field(discriminator="mode"),
]
StreamChoice = Annotated[ExistingStream | NewStream, Field(discriminator="mode")]


class RouteChoice(DraftModel):
    destination: DestinationChoice
    name: Label
    failure_policy: RouteFailurePolicy

    _name = field_validator("name")(_label)


class TopologyDraft(DraftModel):
    reference: SavedHttpConnectorReference
    stream: StreamChoice
    routes: Annotated[tuple[RouteChoice, ...], Field(strict=False, min_length=1, max_length=MAX_DESTINATIONS)]


@dataclass(frozen=True, repr=False)
class PreparedRoute:
    destination_id: int | None
    destination_create: DestinationCreate | None
    name: str
    failure_policy: RouteFailurePolicy

    def create_request(self, stream_id: int, destination_id: int) -> RouteCreate:
        if (type(stream_id) is not int or stream_id <= 0 or type(destination_id) is not int
                or destination_id <= 0 or (self.destination_id is not None
                and destination_id != self.destination_id)):
            raise TopologyRejected()
        return RouteCreate(stream_id=stream_id, destination_id=destination_id,
            name=self.name, failure_policy=self.failure_policy, enabled=False,
            status="DISABLED")


@dataclass(frozen=True, repr=False)
class PreparedTopology:
    """Internal product payloads only; not a public response or apply token."""
    stream_id: int | None
    stream_create: StreamCreate | None
    routes: tuple[PreparedRoute, ...]


def _revision_matches(row, expected):
    return row is not None and row.updated_at is not None and as_utc(row.updated_at) == as_utc(expected)


def _existing_stream(db, choice, reference):
    s = Stream.__table__
    row = db.execute(select(s.c.id, s.c.connector_id, s.c.source_id, s.c.stream_type,
                            s.c.updated_at).where(s.c.id == choice.stream_id)).one_or_none()
    if (not _revision_matches(row, choice.updated_at) or row.connector_id != reference.connector_id
            or row.source_id != reference.source_id or row.stream_type != reference.source_type):
        raise TopologyRejected()
    return row.id


def _reject_duplicate_collection(db, reference, endpoint):
    # Legacy Stream configs may use endpoint_path and http_method. Ambiguous
    # or unsupported configs cannot be assumed to represent another collection.
    s = Stream.__table__
    # Do not load unrelated configuration, headers, bodies or credentials.
    rows = db.execute(select(s.c.config_json["endpoint"].as_string().label("endpoint"),
                             s.c.config_json["endpoint_path"].as_string().label("endpoint_path"),
                             s.c.stream_type)
                      .where(s.c.source_id == reference.source_id)
                      .order_by(s.c.id).limit(MAX_SOURCE_STREAMS + 1)).all()
    if len(rows) > MAX_SOURCE_STREAMS:
        raise TopologyRejected("SOURCE_COLLECTION_REVIEW_REQUIRED")
    for row in rows:
        if row.stream_type != reference.source_type:
            raise TopologyRejected("SOURCE_COLLECTION_REVIEW_REQUIRED")
        if (row.endpoint and row.endpoint_path and row.endpoint != row.endpoint_path):
            raise TopologyRejected("SOURCE_COLLECTION_REVIEW_REQUIRED")
        path = row.endpoint or row.endpoint_path
        if not valid_discovery_path(path):
            raise TopologyRejected("SOURCE_COLLECTION_REVIEW_REQUIRED")
        # Same endpoint may produce overlapping events even with a different
        # verb/filter; require deliberate reuse instead of a second collector.
        if path.rstrip("/") == endpoint.rstrip("/"):
            raise TopologyRejected("REUSE_EXISTING_STREAM_REQUIRED")


def _new_stream(db, choice, reference, sample):
    if type(sample) is not BoundDiscoverySample or sample._draft.reference != reference:
        raise TopologyRejected("CURRENT_DISCOVERY_SAMPLE_REQUIRED")
    endpoint = sample._draft.endpoint
    selected = sample.select(db, choice.selection)
    if not selected.sample_target_met or not selected.field_counts_complete:
        raise TopologyRejected("DISCOVERY_EVIDENCE_INCOMPLETE")
    _reject_duplicate_collection(db, reference, endpoint)
    cfg = {
        "method": "GET", "endpoint": endpoint,
        "event_array_path": choice.selection.event_array_path,
        "event_root_path": "" if choice.selection.event_root_path == "$" else choice.selection.event_root_path,
        "pagination": {"type": "none"},
        "union_schema": {
            "total_events": selected.total_events,
            "fields": [{"field_path": f.field_path, "field_type": f.field_type,
                        "occurrence_count": f.occurrence_count, "sample_values": []}
                       for f in selected.fields],
        },
    }
    if choice.checkpoint is not None:
        # A sample-only checkpoint candidate must not become a persisted
        # vendor incremental contract without the owned live observation.
        confirm_event_checkpoint(db, sample, choice.selection, choice.checkpoint)
        from app.native_mcp.vendor_cursor import verified_cursor_config
        cfg.update(verified_cursor_config(db,sample,choice.selection,choice.checkpoint))
    return StreamCreate(name=choice.name, connector_id=reference.connector_id,
        source_id=reference.source_id, stream_type=reference.source_type,
        config_json=cfg, polling_interval=choice.polling_interval,
        enabled=False, status="STOPPED")


def _destination_create(choice):
    if type(choice) is NewSyslogDestination:
        cfg = {"host": choice.host, "port": choice.port}
        if choice.timeout_seconds is not None:
            cfg["timeout_seconds"] = choice.timeout_seconds
        if choice.destination_type == "SYSLOG_TLS":
            cfg.update(tls_enabled=True, tls_verify_mode="strict")
        dtype = choice.destination_type
    elif type(choice) is NewWebhookDestination:
        cfg = {"url": choice.url, "payload_mode": choice.payload_mode}
        dtype = "WEBHOOK_POST"
    else:
        raise TopologyRejected()
    validate_destination_config(dtype, cfg)
    return DestinationCreate(name=choice.name, destination_type=dtype,
                             config_json=cfg, enabled=False)


def prepare_topology(db, draft: TopologyDraft, *, sample: BoundDiscoverySample | None = None) -> PreparedTopology:
    """Revalidate product identities and return disabled create payloads.

    Observed duplicate checks are not a lock or idempotency reservation.
    Apply must enforce race-safe mutation authority before committing.
    """
    if type(draft) is not TopologyDraft:
        raise TopologyRejected()
    try:
        # Internal model_copy(update=...) does not revalidate Pydantic inputs.
        # Reconstruct before any product payload or DB lookup.
        draft = TopologyDraft.model_validate(draft.model_dump())
        with db.no_autoflush:
            require_current_http_reference(db, draft.reference)
            if type(draft.stream) is ExistingStream:
                if sample is not None:
                    raise TopologyRejected()
                stream_id = _existing_stream(db, draft.stream, draft.reference)
                stream_create = None
            else:
                stream_id = None
                stream_create = _new_stream(db, draft.stream, draft.reference, sample)
            d, r = Destination.__table__, Route.__table__
            existing_ids, new_names, route_names = set(), set(), set()
            routes = []
            for choice in draft.routes:
                key = choice.name.casefold()
                if key in route_names:
                    raise TopologyRejected("DUPLICATE_ROUTE_LABEL")
                route_names.add(key)
                dest = choice.destination
                if type(dest) is ExistingDestination:
                    if dest.destination_id in existing_ids:
                        raise TopologyRejected("DUPLICATE_DESTINATION")
                    existing_ids.add(dest.destination_id)
                    row = db.execute(select(d.c.id, d.c.updated_at)
                                     .where(d.c.id == dest.destination_id)).one_or_none()
                    if not _revision_matches(row, dest.updated_at):
                        raise TopologyRejected()
                    if stream_id is not None and db.execute(select(r.c.id).where(
                            r.c.stream_id == stream_id, r.c.destination_id == dest.destination_id
                            ).limit(1)).first() is not None:
                        raise TopologyRejected("REUSE_EXISTING_ROUTE_REQUIRED")
                    routes.append(PreparedRoute(dest.destination_id, None, choice.name, choice.failure_policy))
                else:
                    create = _destination_create(dest)
                    name_key = create.name.lower()
                    if name_key in new_names or db.execute(select(d.c.id).where(
                            func.lower(func.trim(d.c.name)) == name_key).limit(1)).first() is not None:
                        raise TopologyRejected("REUSE_EXISTING_DESTINATION_REQUIRED")
                    new_names.add(name_key)
                    routes.append(PreparedRoute(None, create, choice.name, choice.failure_policy))
            require_current_http_reference(db, draft.reference)
            if sample is not None:
                sample._check(db)
            return PreparedTopology(stream_id, stream_create, tuple(routes))
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected() from None
