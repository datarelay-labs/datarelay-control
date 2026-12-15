"""Shared product Route creation, with caller-owned transaction."""
from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session
from app.destinations.models import Destination
from app.routes.models import Route
from app.routes.schemas import RouteCreate
from app.streams.models import Stream
from app.platform_admin import journal
from app.platform_admin.config_entity_snapshots import serialize_route_config


def _duplicate_route(db: Session, stream_id: int, destination_id: int, *, exclude_route_id: int | None = None) -> Route | None:
    query = db.query(Route).filter(
        Route.stream_id == int(stream_id),
        Route.destination_id == int(destination_id),
    )
    if exclude_route_id is not None:
        query = query.filter(Route.id != int(exclude_route_id))
    return query.order_by(Route.id.asc()).first()


def _raise_duplicate_route(stream_id: int, destination_id: int) -> None:
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "error_code": "ROUTE_DUPLICATE",
            "message": (
                f"Route already exists for stream_id={stream_id} and destination_id={destination_id}. "
                "Use the existing route or choose a different destination."
            ),
            "stream_id": int(stream_id),
            "destination_id": int(destination_id),
        },
    )


def stage_route_create(db: Session, payload: RouteCreate, request: Request) -> Route:
    """Stage the existing product create and journal; never commit or rollback."""
    stream = db.query(Stream).filter(Stream.id == payload.stream_id).first()
    if stream is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "STREAM_NOT_FOUND", "message": f"stream not found: {payload.stream_id}"},
        )
    destination = db.query(Destination).filter(Destination.id == payload.destination_id).first()
    if destination is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "DESTINATION_NOT_FOUND", "message": f"destination not found: {payload.destination_id}"},
        )
    if _duplicate_route(db, payload.stream_id, payload.destination_id) is not None:
        _raise_duplicate_route(payload.stream_id, payload.destination_id)

    enabled = True if payload.enabled is None else bool(payload.enabled)
    if payload.status is not None and payload.enabled is None:
        status_value = str(payload.status).strip().upper() or "DISABLED"
        enabled = status_value == "ENABLED"
        route_status = status_value
    else:
        route_status = "ENABLED" if enabled else "DISABLED"
    row = Route(
        stream_id=payload.stream_id,
        destination_id=payload.destination_id,
        name=payload.name,
        description=payload.description,
        enabled=enabled,
        failure_policy=payload.failure_policy or "LOG_AND_CONTINUE",
        formatter_config_json=dict(payload.formatter_config_json or {}),
        rate_limit_json=dict(payload.rate_limit_json or {}),
        status=route_status,
    )
    db.add(row)
    db.flush()
    db.refresh(row)
    stream_name = str(stream.name)
    journal.record_audit_event(
        db,
        action="ROUTE_CREATED",
        entity_type="ROUTE",
        entity_id=int(row.id),
        entity_name=stream_name,
        details={
            "stream_id": int(row.stream_id),
            "destination_id": int(row.destination_id),
            "enabled": bool(row.enabled),
        },
        request=request,
    )
    journal.record_config_version(
        db,
        entity_type="ROUTE_CONFIG",
        entity_id=int(row.id),
        entity_name=stream_name,
        summary="Route created",
        snapshot_before=None,
        snapshot_after=serialize_route_config(row),
    )
    return row
