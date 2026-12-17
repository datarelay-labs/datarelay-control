"""Shared product Stream mutations, with caller-owned transaction."""
from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session
from app.database import utcnow
from app.config_concurrency import pop_expected_updated_at, require_fresh_updated_at
from app.connectors.models import Connector
from app.sources.models import Source
from app.streams.models import Stream
from app.streams.schemas import StreamCreate, StreamUpdate
from app.platform_admin import journal
from app.platform_admin.config_entity_snapshots import serialize_stream_config


def stage_stream_create(db: Session, payload: StreamCreate, request: Request) -> Stream:
    """Stage the existing product create and journal; never commit or rollback."""
    connector = db.query(Connector).filter(Connector.id == payload.connector_id).first()
    if connector is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "CONNECTOR_NOT_FOUND", "message": f"connector not found: {payload.connector_id}"},
        )

    source = db.query(Source).filter(Source.id == payload.source_id).first()
    if source is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "SOURCE_NOT_FOUND", "message": f"source not found: {payload.source_id}"},
        )

    if int(source.connector_id) != int(payload.connector_id):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "SOURCE_CONNECTOR_MISMATCH", "message": "source does not belong to connector"},
        )

    row = Stream(
        name=payload.name,
        connector_id=payload.connector_id,
        source_id=payload.source_id,
        stream_type=payload.stream_type or "HTTP_API_POLLING",
        config_json=dict(payload.config_json or {}),
        polling_interval=int(payload.polling_interval or 60),
        # Create ≠ Start: default disabled + STOPPED so scheduler cannot deliver until /start.
        enabled=False if payload.enabled is None else bool(payload.enabled),
        # Runtime status is owned by /start and /stop — never forge RUNNING via create.
        status="STOPPED",
        rate_limit_json=dict(payload.rate_limit_json or {}),
    )
    db.add(row)
    db.flush()
    db.refresh(row)
    journal.record_audit_event(
        db,
        action="STREAM_CREATED",
        entity_type="STREAM",
        entity_id=int(row.id),
        entity_name=str(row.name),
        details={"connector_id": int(row.connector_id), "source_id": int(row.source_id)},
        request=request,
    )
    journal.record_config_version(
        db,
        entity_type="STREAM_CONFIG",
        entity_id=int(row.id),
        entity_name=str(row.name),
        summary="Stream created",
        snapshot_before=None,
        snapshot_after=serialize_stream_config(row),
    )
    return row


def stage_stream_update(db: Session, stream_id: int, payload: StreamUpdate, request: Request) -> Stream:
    """Stage product update and journal; caller owns commit/rollback."""
    # Row lock makes the expected_updated_at precondition authoritative for concurrent writers.
    row = db.query(Stream).filter(Stream.id == stream_id).with_for_update().first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "STREAM_NOT_FOUND", "message": f"stream not found: {stream_id}"},
        )

    update = payload.model_dump(exclude_unset=True)
    expected_updated_at = pop_expected_updated_at(update)
    require_fresh_updated_at(
        entity_label="Stream",
        error_code="STREAM_STALE_WRITE",
        current_updated_at=getattr(row, "updated_at", None),
        expected_updated_at=expected_updated_at,
    )
    # Defense in depth: status / source_type must never mutate via configuration PUT.
    update.pop("status", None)
    update.pop("source_type", None)
    if "connector_id" in update:
        connector = db.query(Connector).filter(Connector.id == int(update["connector_id"])).first()
        if connector is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error_code": "CONNECTOR_NOT_FOUND", "message": f"connector not found: {update['connector_id']}"},
            )

    if "source_id" in update:
        source = db.query(Source).filter(Source.id == int(update["source_id"])).first()
        if source is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error_code": "SOURCE_NOT_FOUND", "message": f"source not found: {update['source_id']}"},
            )

    connector_id = int(update.get("connector_id", row.connector_id))
    source_id = int(update.get("source_id", row.source_id))
    source = db.query(Source).filter(Source.id == source_id).first()
    if source is None or int(source.connector_id) != connector_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "SOURCE_CONNECTOR_MISMATCH", "message": "source does not belong to connector"},
        )

    before_snap = serialize_stream_config(row)
    for key, value in update.items():
        setattr(row, key, value)
    row.updated_at = utcnow()
    after_snap = serialize_stream_config(row)
    journal.record_audit_event(
        db,
        action="STREAM_UPDATED",
        entity_type="STREAM",
        entity_id=stream_id,
        entity_name=str(row.name),
        details={"updated_fields": sorted(update.keys())},
        request=request,
    )
    journal.record_config_version(
        db,
        entity_type="STREAM_CONFIG",
        entity_id=stream_id,
        entity_name=str(row.name),
        summary=f"Stream fields: {','.join(sorted(update.keys()))}",
        snapshot_before=before_snap,
        snapshot_after=after_snap,
    )
    db.flush()
    return row
