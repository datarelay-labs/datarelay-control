"""Internal saved disabled-route preview using the existing no-send pipeline.

The caller must establish product read authority and sample ownership.
No registration, source collection, state mutation, or delivery is authorized.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from pydantic import AwareDatetime, Field
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from app.config_concurrency import as_utc
from app.connectors.source_reference import PositiveId, SavedHttpConnectorReference, require_current_http_reference
from app.destinations.models import Destination
from app.http.discovery_sample_limits import validate_sample_structure
from app.mappings.models import Mapping
from app.native_mcp.topology_plan import DraftModel, TopologyRejected
from app.routes.models import Route
from app.runtime.preview_service import PreviewRequestError, run_e2e_draft_preview
from app.runtime.schemas import E2EDraftPreviewRequest, E2EDraftPreviewResponse
from app.streams.models import Stream

MAX_PREVIEW_EVENTS = 10


class SavedRoutePreviewReference(DraftModel):
    reference: SavedHttpConnectorReference
    stream_id: PositiveId
    stream_updated_at: AwareDatetime
    route_id: PositiveId
    route_updated_at: AwareDatetime
    destination_id: PositiveId
    destination_updated_at: AwareDatetime
    max_events: Annotated[int, Field(ge=1, le=MAX_PREVIEW_EVENTS)] = 5


@dataclass(frozen=True, repr=False)
class SavedRoutePreview:
    # Internal evidence only. The product preview applies its existing display
    # masking, but is not a general secret-detector or public MCP response.
    result: E2EDraftPreviewResponse
    route_enabled: bool
    destination_enabled: bool
    delivery_performed: bool = False
    checkpoint_advanced: bool = False
    persisted: bool = False


def _matches(row, expected):
    return row is not None and row.updated_at is not None and as_utc(row.updated_at) == as_utc(expected)


def preview_saved_route(factory: sessionmaker, ref: SavedRoutePreviewReference,
                        sample: dict | list) -> SavedRoutePreview:
    """Evaluate one saved, stopped topology against bounded caller-owned JSON.

    PostgreSQL repeatable-read/read-only guarantees one coherent catalog
    snapshot for this invocation, not an apply token or future revision proof.
    """
    if not isinstance(factory, sessionmaker) or type(ref) is not SavedRoutePreviewReference:
        raise TopologyRejected()
    try:
        ref = SavedRoutePreviewReference.model_validate(ref.model_dump())
        validate_sample_structure(sample)
        with factory() as db:
            if db.get_bind().dialect.name != "postgresql":
                raise TopologyRejected("POSTGRESQL_TRANSACTION_REQUIRED")
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            with db.no_autoflush:
                require_current_http_reference(db, ref.reference)
                stream = db.get(Stream, ref.stream_id)
                route = db.get(Route, ref.route_id)
                dest = db.get(Destination, ref.destination_id)
                if (not _matches(stream, ref.stream_updated_at)
                        or not _matches(route, ref.route_updated_at)
                        or not _matches(dest, ref.destination_updated_at)
                        or stream.connector_id != ref.reference.connector_id
                        or stream.source_id != ref.reference.source_id
                        or stream.stream_type != ref.reference.source_type
                        or route.stream_id != stream.id or route.destination_id != dest.id):
                    raise TopologyRejected()
                if stream.enabled or stream.status != "STOPPED" or route.enabled or route.status != "DISABLED":
                    raise TopologyRejected("STOPPED_DISABLED_ROUTE_REQUIRED")
                if dest.destination_type not in {"SYSLOG_UDP", "SYSLOG_TCP", "SYSLOG_TLS", "WEBHOOK_POST"}:
                    raise TopologyRejected("UNSUPPORTED_PREVIEW_DESTINATION")
                mapping = db.execute(select(Mapping).where(Mapping.stream_id == stream.id)).scalar_one_or_none()
                # The runner currently loads explicit Mapping paths, including
                # null when absent. Do not guess extraction from draft config.
                if mapping is None:
                    raise TopologyRejected("SAVED_MAPPING_REQUIRED")
                array = mapping.event_array_path
                root = mapping.event_root_path
                result = run_e2e_draft_preview(E2EDraftPreviewRequest(payload=sample,
                    stream_id=stream.id, route_id=route.id, event_array_path=array,
                    event_root_path=root, max_events=ref.max_events), db=db, include_disabled_route=True)
                return SavedRoutePreview(result, bool(route.enabled), bool(dest.enabled))
    except TopologyRejected:
        raise
    except PreviewRequestError as exc:
        # Only a fixed outcome can cross this internal error boundary.
        detail = getattr(exc, "detail", None)
        if isinstance(detail, dict) and detail.get("error_code") == "PREVIEW_PERSISTENCE_REQUIRED":
            raise TopologyRejected("PREVIEW_PERSISTENCE_REQUIRED") from None
        raise TopologyRejected("SAVED_ROUTE_PREVIEW_REJECTED") from None
    except Exception:
        raise TopologyRejected("SAVED_ROUTE_PREVIEW_REJECTED") from None
