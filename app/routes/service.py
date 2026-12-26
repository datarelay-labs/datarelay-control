"""Shared product Route mutations, with caller-owned transaction."""
from fastapi import HTTPException, Request, status
from datetime import UTC, datetime
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.database import utcnow
from app.destinations.models import Destination
from app.routes.models import Route
from app.routes.schemas import RouteCreate, RouteUpdate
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

class RouteStageConflict(Exception):
    """Internal conflict context; caller must roll back before readback."""
    def __init__(self, stream_id, destination_id):
        self.stream_id = stream_id
        self.destination_id = destination_id
        super().__init__("ROUTE_UPDATE_CONFLICT")


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _canonicalize_route_enabled_status(update: dict) -> None:
    """Keep ``enabled`` and ``status`` coherent on write; ``enabled`` wins when both set."""

    if "enabled" in update and "status" not in update:
        update["status"] = "ENABLED" if bool(update["enabled"]) else "DISABLED"
    elif "status" in update and "enabled" not in update:
        status_value = str(update["status"] or "").strip().upper() or "DISABLED"
        update["status"] = status_value
        update["enabled"] = status_value == "ENABLED"
    elif "enabled" in update and "status" in update:
        update["status"] = "ENABLED" if bool(update["enabled"]) else "DISABLED"


def stage_route_update(db: Session, route_id: int, payload: RouteUpdate, request: Request) -> Route:
    """Stage product update and journal; caller owns commit/rollback."""
    # Row lock makes the expected_updated_at precondition authoritative for concurrent writers.
    row = db.query(Route).filter(Route.id == route_id).with_for_update().first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "ROUTE_NOT_FOUND", "message": f"route not found: {route_id}"},
        )

    update = payload.model_dump(exclude_unset=True)
    expected_updated_at = update.pop("expected_updated_at")
    current_updated_at = getattr(row, "updated_at", None)
    if current_updated_at is None or _as_utc(current_updated_at) != _as_utc(expected_updated_at):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "ROUTE_STALE_WRITE",
                "message": (
                    "Route changed since you started editing. Refresh the latest route "
                    "before saving again; unsaved local edits are not applied."
                ),
                "expected_updated_at": expected_updated_at.isoformat(),
                "current_updated_at": current_updated_at.isoformat() if current_updated_at is not None else None,
            },
        )

    if "stream_id" in update:
        stream = db.query(Stream).filter(Stream.id == int(update["stream_id"])).first()
        if stream is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error_code": "STREAM_NOT_FOUND", "message": f"stream not found: {update['stream_id']}"},
            )
    if "destination_id" in update:
        destination = db.query(Destination).filter(Destination.id == int(update["destination_id"])).first()
        if destination is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error_code": "DESTINATION_NOT_FOUND", "message": f"destination not found: {update['destination_id']}"},
            )

    next_stream_id = int(update.get("stream_id", row.stream_id))
    next_destination_id = int(update.get("destination_id", row.destination_id))
    if _duplicate_route(db, next_stream_id, next_destination_id, exclude_route_id=route_id) is not None:
        _raise_duplicate_route(next_stream_id, next_destination_id)

    prev_enabled = bool(row.enabled)
    route_before = serialize_route_config(row)
    _canonicalize_route_enabled_status(update)
    try:
        for key, value in update.items():
            setattr(row, key, value)
        if bool(row.enabled):
            row.disable_reason = None
        # Ensure concurrency token advances even when SQLAlchemy onupdate is skipped in tests.
        row.updated_at = utcnow()
        # Queries and journal helpers may autoflush the mutated Route; keep the whole
        # post-mutation section inside the conflict handler so uniqueness races never 500.
        stream = db.query(Stream).filter(Stream.id == int(row.stream_id)).first()
        stream_name = str(stream.name) if stream is not None else None
        if prev_enabled and not bool(row.enabled):
            journal.record_audit_event(
                db,
                action="ROUTE_DISABLED",
                entity_type="ROUTE",
                entity_id=route_id,
                entity_name=stream_name,
                details={"stream_id": int(row.stream_id), "destination_id": int(row.destination_id)},
                request=request,
            )
        elif not prev_enabled and bool(row.enabled):
            journal.record_audit_event(
                db,
                action="ROUTE_ENABLED",
                entity_type="ROUTE",
                entity_id=route_id,
                entity_name=stream_name,
                details={"stream_id": int(row.stream_id), "destination_id": int(row.destination_id)},
                request=request,
            )
        journal.record_audit_event(
            db,
            action="ROUTE_UPDATED",
            entity_type="ROUTE",
            entity_id=route_id,
            entity_name=stream_name,
            details={"updated_fields": sorted(update.keys())},
            request=request,
        )
        journal.record_config_version(
            db,
            entity_type="ROUTE_CONFIG",
            entity_id=route_id,
            entity_name=stream_name,
            summary=f"Route updated ({','.join(sorted(update.keys()))})",
            snapshot_before=route_before,
            snapshot_after=serialize_route_config(row),
        )
        db.flush()
    except IntegrityError as exc:
        raise RouteStageConflict(next_stream_id, next_destination_id) from exc
    return row
