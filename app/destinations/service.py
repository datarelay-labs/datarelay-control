"""Shared product Destination creation, with caller-owned transaction."""
from fastapi import HTTPException, Request, status
from sqlalchemy import func, text
from sqlalchemy.orm import Session
from starlette.status import HTTP_422_UNPROCESSABLE_CONTENT
from app.destinations.config_validation import validate_destination_config
from app.destinations.models import Destination
from app.destinations.schemas import DestinationCreate
from app.platform_admin import journal
from app.platform_admin.config_entity_snapshots import serialize_destination_config


def lock_destination_name(db: Session, name: str) -> None:
    """Serialize matching names within the product create/rename boundary."""
    if db.get_bind().dialect.name == "postgresql":
        key = "control:destination-name:" + name.strip().lower()
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key})


def _ensure_destination_name_free(db: Session, name: str, *, exclude_id: int | None = None) -> None:
    """Reject a second destination with the same (case-insensitive, trimmed) name (F-139)."""

    wanted = str(name or "").strip().lower()
    if not wanted:
        return
    lock_destination_name(db, name)
    query = db.query(Destination.id).filter(func.lower(func.trim(Destination.name)) == wanted)
    if exclude_id is not None:
        query = query.filter(Destination.id != exclude_id)
    if query.first() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "DESTINATION_NAME_EXISTS",
                "field": "name",
                "message": f"A destination named {str(name).strip()!r} already exists. Choose a different name.",
            },
        )


def stage_destination_create(db: Session, payload: DestinationCreate, request: Request) -> Destination:
    """Stage the existing product create and journal; never commit or rollback."""
    _ensure_destination_name_free(db, payload.name)
    try:
        validate_destination_config(payload.destination_type, dict(payload.config_json or {}))
    except ValueError as exc:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error_code": "INVALID_DESTINATION_CONFIG", "message": str(exc)},
        ) from exc
    row = Destination(
        name=payload.name,
        destination_type=payload.destination_type,
        config_json=dict(payload.config_json or {}),
        rate_limit_json=dict(payload.rate_limit_json or {}),
        enabled=True if payload.enabled is None else bool(payload.enabled),
    )
    db.add(row)
    db.flush()
    db.refresh(row)
    journal.record_audit_event(
        db,
        action="DESTINATION_CREATED",
        entity_type="DESTINATION",
        entity_id=int(row.id),
        entity_name=str(row.name),
        details={"destination_type": str(row.destination_type)},
        request=request,
    )
    journal.record_config_version(
        db,
        entity_type="DESTINATION_CONFIG",
        entity_id=int(row.id),
        entity_name=str(row.name),
        summary="Destination created",
        snapshot_before=None,
        snapshot_after=serialize_destination_config(row),
    )
    return row
