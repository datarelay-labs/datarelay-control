"""DB repository for routes."""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.routes.models import Route


def get_enabled_routes_by_stream_id(db: Session, stream_id: int) -> list[Route]:
    """Return enabled routes using DB-side filtering."""

    return (
        db.query(Route)
        .filter(Route.stream_id == stream_id, Route.enabled == True)  # noqa: E712
        .all()
    )


def update_route_status(db: Session, route_id: int, status: str) -> Route | None:
    """Update route status by route id."""

    route = db.query(Route).filter(Route.id == route_id).first()
    if route is None:
        return None

    route.status = status
    db.add(route)
    return route


# Start of ``Route.disable_reason`` when the failure policy, not an operator, turned the Route off.
AUTO_DISABLE_REASON_PREFIX = "Turned off by its failure policy"


def failure_policy_disable_reason(error: str) -> str:
    """Operator-facing reason for an automatic disable, within the column length."""

    return f"{AUTO_DISABLE_REASON_PREFIX} after a failed delivery: {' '.join(str(error).split())}"[:512]


def disable_route(db: Session, route_id: int, *, reason: str | None = None) -> Route | None:
    """Disable route and set DISABLED status."""

    route = db.query(Route).filter(Route.id == route_id).first()
    if route is None:
        return None

    route.enabled = False
    if hasattr(route, "status"):
        route.status = "DISABLED"
    if reason:
        route.disable_reason = reason
    db.add(route)
    return route
