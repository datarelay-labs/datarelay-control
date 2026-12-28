"""Route HTTP routes — placeholder responses only."""


from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.catalog_pagination import CatalogPage, catalog_page
from app.database import get_db, get_db_read_bounded
from app.platform_admin import journal
from app.destinations.models import Destination
from app.logs.models import DeliveryLog
from app.route_transform.models import RouteEnrichment, RouteMapping
from app.routes.models import Route
from app.routes import service as route_service
from app.routes.service import _duplicate_route, _raise_duplicate_route, stage_route_create
from app.routes.schemas import RouteCreate, RouteRead, RouteUpdate
from app.streams.delete_scope import purge_runtime_analytics
from app.streams.models import Stream

router = APIRouter()


@router.get("/", response_model=list[RouteRead])
async def list_routes(
    response: Response,
    db: Session = Depends(get_db_read_bounded),
    page: CatalogPage = Depends(catalog_page),
) -> list[RouteRead]:
    return read_routes_catalog(response, db, page)


def read_routes_catalog(response: Response, db: Session, page: CatalogPage) -> list[RouteRead]:
    rows = page.load(db.query(Route).order_by(Route.id.asc()), response)
    return [RouteRead.model_validate(r) for r in rows]


@router.post("/", response_model=RouteRead, status_code=status.HTTP_201_CREATED)
async def create_route(payload: RouteCreate, request: Request, db: Session = Depends(get_db)) -> RouteRead:
    try:
        row = stage_route_create(db, payload, request)
    except IntegrityError as exc:
        db.rollback()
        if _duplicate_route(db, payload.stream_id, payload.destination_id) is not None:
            _raise_duplicate_route(payload.stream_id, payload.destination_id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "ROUTE_CREATE_CONFLICT",
                "message": "Route could not be created because the requested configuration conflicts with current state.",
            },
        ) from exc
    db.commit()
    db.refresh(row)
    return RouteRead.model_validate(row)


@router.get("/{route_id}", response_model=RouteRead)
async def get_route(route_id: int, db: Session = Depends(get_db)) -> RouteRead:
    row = db.query(Route).filter(Route.id == route_id).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error_code": "ROUTE_NOT_FOUND", "message": f"route not found: {route_id}"},
        )
    return RouteRead.model_validate(row)


@router.put("/{route_id}", response_model=RouteRead)
async def update_route(route_id: int, payload: RouteUpdate, request: Request, db: Session = Depends(get_db)) -> RouteRead:
    next_stream_id = next_destination_id = None
    try:
        row = route_service.stage_route_update(db, route_id, payload, request)
        next_stream_id, next_destination_id = row.stream_id, row.destination_id
        db.commit()
    except (route_service.RouteStageConflict, IntegrityError) as exc:
        if isinstance(exc, route_service.RouteStageConflict):
            next_stream_id, next_destination_id = exc.stream_id, exc.destination_id
        db.rollback()
        if (next_stream_id is not None and next_destination_id is not None
                and route_service._duplicate_route(db, next_stream_id, next_destination_id, exclude_route_id=route_id) is not None):
            _raise_duplicate_route(next_stream_id, next_destination_id)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "ROUTE_UPDATE_CONFLICT",
                "message": "Route could not be updated because the requested configuration conflicts with current state.",
            },
        ) from exc
    db.refresh(row)
    return RouteRead.model_validate(row)


@router.delete("/{route_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_route(route_id: int, request: Request, db: Session = Depends(get_db)) -> None:
    with journal.audit_delete_failure(db, entity_type="ROUTE", entity_id=route_id, request=request):
        row = db.query(Route).filter(Route.id == route_id).first()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"error_code": "ROUTE_NOT_FOUND", "message": f"route not found: {route_id}"},
            )
        if bool(getattr(row, "enabled", True)):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error_code": "ROUTE_DELETE_WHILE_ENABLED",
                    "message": "Disable the route before deleting it.",
                },
            )
        # delivery_logs.route_id FK — detach historical rows so the route row can be removed.
        db.query(DeliveryLog).filter(DeliveryLog.route_id == route_id).update(
            {DeliveryLog.route_id: None},
            synchronize_session=False,
        )
        # Owned 1:1 transform rows lack ON DELETE CASCADE — remove them with the route.
        db.query(RouteMapping).filter(RouteMapping.route_id == route_id).delete(synchronize_session=False)
        db.query(RouteEnrichment).filter(RouteEnrichment.route_id == route_id).delete(synchronize_session=False)
        stream = db.query(Stream).filter(Stream.id == int(row.stream_id)).first()
        stream_name = str(stream.name) if stream is not None else None
        stream_id = int(row.stream_id)
        destination_id = int(row.destination_id)
        try:
            # Analytics buckets are keyed by plain route_id (no FK): drop them so the deleted route
            # stops reporting metrics. Alert history belongs to the surviving stream and is kept.
            purge_runtime_analytics(db, route_id=int(route_id))
            db.delete(row)
            journal.record_audit_event(
                db,
                action="ROUTE_DELETED",
                entity_type="ROUTE",
                entity_id=int(route_id),
                entity_name=stream_name,
                details={"stream_id": stream_id, "destination_id": destination_id},
                request=request,
            )
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error_code": "ROUTE_DELETE_BLOCKED_DEPENDENCY",
                    "message": (
                        "Route cannot be deleted while dependent configuration still references it. "
                        "Remove route-scoped dependencies first."
                    ),
                },
            ) from exc
