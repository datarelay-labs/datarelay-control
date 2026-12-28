"""Pydantic schemas for Destination API."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


DestinationTypeLiteral = Literal["SYSLOG_UDP", "SYSLOG_TCP", "SYSLOG_TLS", "WEBHOOK_POST", "AI_PROVIDER_POST"]


DESTINATION_NAME_MAX_LENGTH = 255  # destinations.name is VARCHAR(255)


def _require_non_blank_name(value: str | None) -> str | None:
    if value is None:
        return value
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Destination name must be a non-empty string")
    if len(value.strip()) > DESTINATION_NAME_MAX_LENGTH:
        raise ValueError(f"Destination name must be {DESTINATION_NAME_MAX_LENGTH} characters or fewer")
    return value


class DestinationBase(BaseModel):
    name: str | None = None
    destination_type: DestinationTypeLiteral | None = None
    config_json: dict | None = None
    rate_limit_json: dict | None = None
    enabled: bool | None = None

    @field_validator("name")
    @classmethod
    def _name_not_blank(cls, value: str | None) -> str | None:
        return _require_non_blank_name(value)


class DestinationCreate(DestinationBase):
    name: str
    destination_type: DestinationTypeLiteral
    config_json: dict
    rate_limit_json: dict | None = None
    enabled: bool | None = True


class DestinationPreviewTest(DestinationBase):
    """Body for POST /destinations/preview-test — same shape as create, without persisting."""

    name: str
    destination_type: DestinationTypeLiteral
    config_json: dict
    destination_id: int | None = Field(
        default=None,
        ge=1,
        description="Saved destination being edited. Masked values are then filled in on the server from its stored configuration.",
    )


class DestinationUpdate(DestinationBase):
    """Partial destination update. ``expected_updated_at`` is the optimistic-concurrency token."""

    expected_updated_at: datetime


class DestinationRead(DestinationBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    destination_type: DestinationTypeLiteral
    config_json: dict
    rate_limit_json: dict
    enabled: bool
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_connectivity_test_at: datetime | None = None
    last_connectivity_test_success: bool | None = None
    last_connectivity_test_latency_ms: float | None = None
    last_connectivity_test_message: str | None = None


class DestinationRouteUsage(BaseModel):
    """One route linking a stream to this destination."""

    route_id: int
    stream_id: int
    stream_name: str
    route_enabled: bool
    route_status: str


class DestinationListItem(DestinationRead):
    """List row including route/stream usage (routes table is source of truth)."""

    streams_using_count: int
    routes: list[DestinationRouteUsage]


class DestinationDeleteImpact(BaseModel):
    """What deleting a destination retains (delivery logs) and removes (replay jobs)."""

    destination_id: int
    routes: int
    streams: int
    delivery_logs_retained: int
    pending_replay_jobs: int
    completed_replay_jobs: int


class DestinationTestResult(BaseModel):
    """Result of POST /destinations/{id}/test (connectivity probe)."""

    success: bool
    latency_ms: float
    message: str
    tested_at: str
    detail: dict | None = None


class DestinationTestDeliveryRequest(BaseModel):
    """Bounded synthetic delivery request. Arbitrary operator payloads are intentionally unsupported."""

    count: int = Field(default=10, ge=1, le=100)


class DestinationTestDeliveryResult(BaseModel):
    """Result of a bounded synthetic delivery to one saved Destination."""

    success: bool
    destination_id: int
    destination_name: str
    destination_type: DestinationTypeLiteral
    target: str
    transport_format: str
    logical_event_count: int
    test_delivery_id: str
    tested_at: str
    message: str
