"""Positive metadata projections of existing product Runtime read services."""
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.connectors.source_reference import PositiveId
from app.runtime.schemas import StreamHealthSummary, StreamRuntimeSummary, StreamHealthState, RouteHealthState

Window = Literal["15m", "1h", "6h", "24h"]
LogLimit = Annotated[int, Field(strict=True, ge=1, le=50)]
MAX_ROUTES = 64


class RuntimeRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    stream_id: PositiveId
    window: Window = "1h"
    limit: LogLimit = 20


class RouteHealth(BaseModel):
    route_id: int
    destination_id: int
    health: RouteHealthState
    route_enabled: bool
    destination_enabled: bool
    success_count: int
    failure_count: int
    last_error_code: str | None


class RuntimeHealth(BaseModel):
    stream_id: int
    stream_status: str
    health: StreamHealthState
    summary: StreamHealthSummary
    counts: StreamRuntimeSummary
    routes: list[RouteHealth]
    routes_truncated: bool


class RouteMetrics(BaseModel):
    route_id: int
    eps_current: float
    events: int
    delivered: int
    failed: int


class RuntimeMetrics(BaseModel):
    stream_id: int
    window_seconds: int
    events: int
    delivered: int
    failed: int
    routes: list[RouteMetrics]
    routes_truncated: bool


class RuntimeLog(BaseModel):
    id: int
    created_at: datetime
    stream_id: int | None
    route_id: int | None
    destination_id: int | None
    run_id: str | None
    stage: str
    level: str
    status: str | None
    error_code: str | None
    retry_count: int
    http_status: int | None
    latency_ms: int | None


class RuntimeLogs(BaseModel):
    stream_id: int
    window_seconds: int | None
    total_returned: int
    logs: list[RuntimeLog]


def read_runtime(db, operation, query):
    """No new queries or runtime engine. Omit payloads, checkpoint values and free-text errors."""
    from app.runtime import read_service
    from app.runtime.metrics_service import build_stream_runtime_metrics

    if operation == "runtime_health":
        result = read_service.get_stream_runtime_stats_and_health(
            db, query.stream_id, query.limit, window=query.window)
        health = result.health
        return RuntimeHealth(stream_id=health.stream_id, stream_status=health.stream_status,
            health=health.health, summary=health.summary, counts=result.stats.summary,
            routes=[RouteHealth.model_validate(r.model_dump(include=set(RouteHealth.model_fields)))
                    for r in health.routes[:MAX_ROUTES]], routes_truncated=len(health.routes)>MAX_ROUTES)
    if operation == "runtime_metrics":
        result = build_stream_runtime_metrics(db, query.stream_id, window=query.window)
        return RuntimeMetrics(stream_id=result.stream.id, window_seconds=result.metrics_window_seconds,
            events=result.kpis.events_last_hour, delivered=result.kpis.delivered_last_hour,
            failed=result.kpis.failed_last_hour,
            routes=[RouteMetrics(route_id=r.route_id, eps_current=r.eps_current,
                events=r.events_last_hour, delivered=r.delivered_last_hour, failed=r.failed_last_hour)
                for r in result.route_runtime[:MAX_ROUTES]],
            routes_truncated=len(result.route_runtime)>MAX_ROUTES)
    if operation == "runtime_logs":
        result = read_service.search_runtime_logs(db, stream_id=query.stream_id,
            limit=query.limit, window=query.window)
        return RuntimeLogs(stream_id=query.stream_id, window_seconds=result.metrics_window_seconds,
            total_returned=result.total_returned,
            logs=[RuntimeLog.model_validate(r.model_dump(include=set(RuntimeLog.model_fields))) for r in result.logs])
    raise ValueError("Unknown runtime read operation")
