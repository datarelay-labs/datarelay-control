"""Shared product Destination mutations, with caller-owned transaction."""
from fastapi import HTTPException, Request, status
from sqlalchemy import func, text
from sqlalchemy.orm import Session
from app.database import utcnow
from app.config_concurrency import pop_expected_updated_at, require_fresh_updated_at
from starlette.status import HTTP_422_UNPROCESSABLE_CONTENT
from app.security.secrets import preserve_masked_secrets
from app.destinations.config_validation import validate_destination_config
from app.destinations.models import Destination
from app.destinations.schemas import DestinationCreate, DestinationUpdate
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


def stage_destination_update(db: Session, destination_id: int, payload: DestinationUpdate, request: Request) -> Destination:
    """Stage product update and journal; caller owns commit/rollback."""
    # Row lock makes the expected_updated_at precondition authoritative for concurrent writers.
    row = db.query(Destination).filter(Destination.id == destination_id).with_for_update().first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "DESTINATION_NOT_FOUND", "message": f"destination not found: {destination_id}"},
        )

    update = payload.model_dump(exclude_unset=True)
    expected_updated_at = pop_expected_updated_at(update)
    require_fresh_updated_at(
        entity_label="Destination",
        error_code="DESTINATION_STALE_WRITE",
        current_updated_at=getattr(row, "updated_at", None),
        expected_updated_at=expected_updated_at,
    )
    if "name" in update and str(update["name"] or "").strip().lower() != str(row.name or "").strip().lower():
        _ensure_destination_name_free(db, str(update["name"]), exclude_id=destination_id)
    merged_type = str(update.get("destination_type", row.destination_type))
    merged_cfg = dict(row.config_json or {})
    if "config_json" in update and update["config_json"] is not None:
        update["config_json"] = preserve_masked_secrets(
            dict(update["config_json"]),
            dict(row.config_json or {}),
        )
        merged_cfg = dict(update["config_json"])
    try:
        validate_destination_config(merged_type, merged_cfg)
    except ValueError as exc:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error_code": "INVALID_DESTINATION_CONFIG", "message": str(exc)},
        ) from exc

    dest_before = serialize_destination_config(row)
    tested_type, tested_config = str(row.destination_type), dict(row.config_json or {})
    for key, value in update.items():
        if key in {"config_json", "rate_limit_json"} and value is not None:
            setattr(row, key, dict(value))
        else:
            setattr(row, key, value)
    if str(row.destination_type) != tested_type or dict(row.config_json or {}) != tested_config:
        # The stored test result describes the connection it was measured on, not the edited one.
        row.last_connectivity_test_at = None
        row.last_connectivity_test_success = None
        row.last_connectivity_test_latency_ms = None
        row.last_connectivity_test_message = None
    row.updated_at = utcnow()
    journal.record_audit_event(
        db,
        action="DESTINATION_UPDATED",
        entity_type="DESTINATION",
        entity_id=destination_id,
        entity_name=str(row.name),
        details={"updated_fields": sorted(update.keys())},
        request=request,
    )
    journal.record_config_version(
        db,
        entity_type="DESTINATION_CONFIG",
        entity_id=destination_id,
        entity_name=str(row.name),
        summary=f"Destination updated ({','.join(sorted(update.keys()))})",
        snapshot_before=dest_before,
        snapshot_after=serialize_destination_config(row),
    )
    db.flush()
    return row
