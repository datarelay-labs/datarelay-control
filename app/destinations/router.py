"""Destination HTTP routes."""

from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload
from starlette.status import HTTP_422_UNPROCESSABLE_CONTENT

from app.config_concurrency import pop_expected_updated_at, require_fresh_updated_at
from app.catalog_pagination import CatalogPage, catalog_page
from app.database import get_db, get_db_read_bounded, utcnow
from app.destinations.config_validation import validate_destination_config
from app.destinations.delete_impact import destination_delete_impact, detach_destination_history
from app.destinations.models import Destination
from app.destinations.schemas import (
    DestinationCreate,
    DestinationDeleteImpact,
    DestinationListItem,
    DestinationPreviewTest,
    DestinationRead,
    DestinationRouteUsage,
    DestinationTestDeliveryRequest,
    DestinationTestDeliveryResult,
    DestinationTestResult,
    DestinationUpdate,
)
from app.destinations.test_delivery_service import run_bounded_destination_test_delivery
from app.destinations.test_service import run_destination_connectivity_probe, run_destination_connectivity_test
from app.runtime.errors import DestinationSendError
from app.dynamic_routing.models import StreamDynamicRoute
from app.failover_routing.models import StreamFailoverRoute
from app.platform_admin import journal
from app.platform_admin.config_entity_snapshots import serialize_destination_config
from app.routes.models import Route
from app.streams.delete_scope import purge_runtime_analytics
from app.security.secrets import mask_config_payload, preserve_masked_secrets

router = APIRouter()


def _masked_read(row: Destination) -> DestinationRead:
    item = DestinationRead.model_validate(row).model_dump()
    item["config_json"] = mask_config_payload(item.get("config_json") or {}, mask_all_header_values=True)
    return DestinationRead.model_validate(item)


def _usage_by_destination(db: Session, destination_ids: list[int]) -> dict[int, list[DestinationRouteUsage]]:
    if not destination_ids:
        return {}
    rows = (
        db.query(Route)
        .options(joinedload(Route.stream))
        .filter(Route.destination_id.in_(destination_ids))
        .order_by(Route.id.asc())
        .all()
    )
    out: dict[int, list[DestinationRouteUsage]] = defaultdict(list)
    for r in rows:
        stream_name = r.stream.name if r.stream is not None else f"Stream #{r.stream_id}"
        out[r.destination_id].append(
            DestinationRouteUsage(
                route_id=int(r.id),
                stream_id=int(r.stream_id),
                stream_name=stream_name,
                route_enabled=bool(r.enabled),
                route_status=str(r.status or ""),
            )
        )
    return out


@router.get("/", response_model=list[DestinationListItem])
async def list_destinations(
    response: Response,
    db: Session = Depends(get_db_read_bounded),
    page: CatalogPage = Depends(catalog_page),
) -> list[DestinationListItem]:
    return read_destinations_catalog(response, db, page)


def read_destinations_catalog(response: Response, db: Session, page: CatalogPage) -> list[DestinationListItem]:
    dest_rows = page.load(db.query(Destination).order_by(Destination.id.asc()), response)
    usage_map = _usage_by_destination(db, [int(d.id) for d in dest_rows])
    items: list[DestinationListItem] = []
    for row in dest_rows:
        routes = usage_map.get(int(row.id), [])
        distinct_streams = {r.stream_id for r in routes}
        base = _masked_read(row)
        items.append(
            DestinationListItem(
                **base.model_dump(),
                streams_using_count=len(distinct_streams),
                routes=routes,
            )
        )
    return items


def _ensure_destination_name_free(db: Session, name: str, *, exclude_id: int | None = None) -> None:
    """Reject a second destination with the same (case-insensitive, trimmed) name (F-139)."""

    wanted = str(name or "").strip().lower()
    if not wanted:
        return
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


@router.post("/", response_model=DestinationRead, status_code=status.HTTP_201_CREATED)
async def create_destination(payload: DestinationCreate, request: Request, db: Session = Depends(get_db)) -> DestinationRead:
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
    db.commit()
    db.refresh(row)
    return _masked_read(row)


@router.post("/preview-test", response_model=DestinationTestResult)
async def preview_test_destination(
    payload: DestinationPreviewTest, request: Request, db: Session = Depends(get_db)
) -> DestinationTestResult:
    """Connectivity probe using unsaved form values (does not persist results on a destination row)."""

    raw = run_destination_connectivity_probe(str(payload.destination_type), dict(payload.config_json or {}))
    # Outbound side effect — record who initiated the probe.
    journal.record_audit_event(
        db,
        action="DESTINATION_PREVIEW_TESTED",
        entity_type="DESTINATION",
        entity_id=None,
        entity_name=None,
        result="success" if bool(raw.get("success")) else "failure",
        details={
            "destination_type": str(payload.destination_type),
            "latency_ms": raw.get("latency_ms"),
            "message": raw.get("message"),
            "preview": True,
        },
        request=request,
    )
    db.commit()
    return DestinationTestResult.model_validate(raw)


@router.post("/{destination_id}/test", response_model=DestinationTestResult)
async def test_destination(destination_id: int, request: Request, db: Session = Depends(get_db)) -> DestinationTestResult:
    """Send a small probe message to verify syslog/webhook connectivity (does not change runtime delivery)."""

    row = db.query(Destination).filter(Destination.id == destination_id).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "DESTINATION_NOT_FOUND", "message": f"destination not found: {destination_id}"},
        )
    raw = run_destination_connectivity_test(row, db=db)
    now = utcnow()
    row.last_connectivity_test_at = now
    row.last_connectivity_test_success = bool(raw.get("success"))
    row.last_connectivity_test_latency_ms = float(raw.get("latency_ms") or 0.0)
    msg = raw.get("message")
    row.last_connectivity_test_message = str(msg) if msg is not None else None
    db.add(row)
    journal.record_audit_event(
        db,
        action="DESTINATION_TESTED",
        entity_type="DESTINATION",
        entity_id=int(row.id),
        entity_name=str(row.name),
        result="success" if bool(raw.get("success")) else "failure",
        details={
            "destination_type": str(row.destination_type),
            "latency_ms": raw.get("latency_ms"),
            "message": raw.get("message"),
        },
        request=request,
    )
    db.commit()
    db.refresh(row)
    return DestinationTestResult.model_validate(raw)


@router.post("/{destination_id}/test-delivery", response_model=DestinationTestDeliveryResult)
async def bounded_test_delivery(
    destination_id: int,
    payload: DestinationTestDeliveryRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> DestinationTestDeliveryResult:
    """Send 1-100 known synthetic events to one saved Destination without running a Stream."""

    row = db.query(Destination).filter(Destination.id == destination_id).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "DESTINATION_NOT_FOUND", "message": f"destination not found: {destination_id}"},
        )
    if not row.enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "DESTINATION_TEST_DELIVERY_DISABLED",
                "message": "Enable the Destination before sending test events.",
            },
        )

    try:
        raw = run_bounded_destination_test_delivery(row, count=payload.count)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "DESTINATION_TEST_DELIVERY_INVALID", "message": str(exc)},
        ) from exc
    except DestinationSendError as exc:
        journal.record_audit_event(
            db,
            action="DESTINATION_TEST_DELIVERY_FAILED",
            entity_type="DESTINATION",
            entity_id=int(row.id),
            entity_name=str(row.name),
            result="failure",
            details={"destination_type": str(row.destination_type), "logical_event_count": payload.count},
            request=request,
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "error_code": "DESTINATION_TEST_DELIVERY_FAILED",
                "message": "Test delivery failed. Review the Destination settings and receiver status, then retry.",
            },
        ) from exc

    journal.record_audit_event(
        db,
        action="DESTINATION_TEST_DELIVERY_SENT",
        entity_type="DESTINATION",
        entity_id=int(row.id),
        entity_name=str(row.name),
        result="success",
        details={
            "destination_type": str(row.destination_type),
            "logical_event_count": payload.count,
            "test_delivery_id": raw.get("test_delivery_id"),
        },
        request=request,
    )
    db.commit()
    return DestinationTestDeliveryResult.model_validate(raw)


@router.get("/{destination_id}", response_model=DestinationRead)
async def get_destination(destination_id: int, db: Session = Depends(get_db)) -> DestinationRead:
    row = db.query(Destination).filter(Destination.id == destination_id).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "DESTINATION_NOT_FOUND", "message": f"destination not found: {destination_id}"},
        )
    return _masked_read(row)


@router.put("/{destination_id}", response_model=DestinationRead)
async def update_destination(
    destination_id: int, payload: DestinationUpdate, request: Request, db: Session = Depends(get_db)
) -> DestinationRead:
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
    for key, value in update.items():
        if key in {"config_json", "rate_limit_json"} and value is not None:
            setattr(row, key, dict(value))
        else:
            setattr(row, key, value)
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
    db.commit()
    db.refresh(row)
    return _masked_read(row)


@router.get("/{destination_id}/delete-impact", response_model=DestinationDeleteImpact)
async def get_destination_delete_impact(
    destination_id: int, db: Session = Depends(get_db_read_bounded)
) -> DestinationDeleteImpact:
    """What deleting the destination retains (delivery logs) and removes (replay jobs) (E-129/E-130)."""

    if db.query(Destination.id).filter(Destination.id == destination_id).first() is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "DESTINATION_NOT_FOUND", "message": f"destination not found: {destination_id}"},
        )
    return DestinationDeleteImpact(
        destination_id=destination_id, **destination_delete_impact(db, destination_id)
    )


@router.delete("/{destination_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_destination(destination_id: int, request: Request, db: Session = Depends(get_db)) -> None:
    with journal.audit_delete_failure(db, entity_type="DESTINATION", entity_id=destination_id, request=request):
        row = db.query(Destination).filter(Destination.id == destination_id).first()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error_code": "DESTINATION_NOT_FOUND", "message": f"destination not found: {destination_id}"},
            )
        if row.enabled:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error_code": "DESTINATION_DELETE_BLOCKED_ENABLED",
                    "message": "Disable the destination before deleting it.",
                },
            )
        route_count = db.query(Route).filter(Route.destination_id == destination_id).count()
        if route_count > 0:
            distinct_streams = (
                db.query(Route.stream_id).filter(Route.destination_id == destination_id).distinct().count()
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error_code": "DESTINATION_DELETE_BLOCKED_IN_USE",
                    "message": (
                        f"Destination is still used by {distinct_streams} stream(s) "
                        f"via {route_count} route(s). Remove or reassign routes first."
                    ),
                    "route_count": route_count,
                    "stream_count": distinct_streams,
                },
            )
        failover_count = (
            db.query(StreamFailoverRoute)
            .filter(
                or_(
                    StreamFailoverRoute.primary_destination_id == destination_id,
                    StreamFailoverRoute.secondary_destination_id == destination_id,
                )
            )
            .count()
        )
        if failover_count > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error_code": "DESTINATION_DELETE_BLOCKED_FAILOVER",
                    "message": (
                        f"Destination is still referenced by {failover_count} failover binding(s). "
                        "Remove or reassign failover routes first."
                    ),
                    "failover_count": failover_count,
                },
            )
        dynamic_count = (
            db.query(StreamDynamicRoute).filter(StreamDynamicRoute.destination_id == destination_id).count()
        )
        if dynamic_count > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error_code": "DESTINATION_DELETE_BLOCKED_DYNAMIC_ROUTE",
                    "message": (
                        f"Destination is still referenced by {dynamic_count} dynamic route(s). "
                        "Remove or reassign dynamic routes first."
                    ),
                    "dynamic_route_count": dynamic_count,
                },
            )
        dest_name = str(row.name)
        # Counted server-side at delete time so the audit trail records exactly what was retained
        # and removed (delivery logs are kept with destination_id NULL; replay jobs are removed).
        impact = destination_delete_impact(db, int(destination_id))
        try:
            # delivery_logs.destination_id and stream_replay_events.destination_id are foreign keys
            # without cascade: keep the logs (detached) and remove the undeliverable replay jobs so the
            # destination row can be removed instead of failing with a database error (E-129).
            detach_destination_history(db, int(destination_id))
            purge_runtime_analytics(db, destination_id=int(destination_id))
            db.delete(row)
            journal.record_audit_event(
                db,
                action="DESTINATION_DELETED",
                entity_type="DESTINATION",
                entity_id=int(destination_id),
                entity_name=dest_name,
                details={
                    "delivery_logs_retained": impact["delivery_logs_retained"],
                    "pending_replay_jobs_deleted": impact["pending_replay_jobs"],
                    "completed_replay_jobs_deleted": impact["completed_replay_jobs"],
                },
                request=request,
            )
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error_code": "DESTINATION_DELETE_BLOCKED_DEPENDENCY",
                    "message": (
                        "Destination cannot be deleted because other configuration or history still "
                        "references it. Remove its routes, failover and dynamic routes first, then retry."
                    ),
                },
            ) from exc
