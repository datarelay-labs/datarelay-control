"""Regression tests for BFS run 24 (#439): F-2401 uncovered Routes, F-2402 delivery limits."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.destinations.models import Destination
from app.protection.models import PROTECTION_MODE_FULL_MASK
from app.protection.operator_workflow import routes_not_protecting_field, upsert_protection_rule_direct
from app.rate_limit.udp_pacing_config import udp_paced_destination_config
from app.route_protection.models import RouteProtectionRule
from app.routes.models import Route
from app.routes.schemas import RouteCreate, RouteRead, RouteUpdate
from app.streams.models import Stream
from tests.test_wizard_protection_direct import _seed_stream

UNUSABLE = [
    {"enabled": True, "per_second": 0, "burst_size": 0},
    {"per_second": -1},
    {"per_second": 5, "burst_size": 0},
    {"per_second": 5, "burst_size": 1.5},
    {"burst_size": 5},
    {"max_retry": 101},
    {"max_retry": -1},
    {"initial_backoff_sec": -1},
    {"max_delivery_time_sec": -5},
    {"batch_size": 0},
]


@pytest.mark.parametrize("limits", UNUSABLE)
def test_route_writes_refuse_limits_that_would_fail_every_delivery(limits: dict) -> None:
    with pytest.raises(ValidationError):
        RouteCreate(stream_id=1, destination_id=1, rate_limit_json=limits)
    with pytest.raises(ValidationError):
        RouteUpdate(expected_updated_at=datetime.now(timezone.utc), rate_limit_json=limits)
    # A Route saved before the check can still be opened and corrected.
    assert RouteRead(id=1, rate_limit_json=limits).rate_limit_json == limits


@pytest.mark.parametrize(
    "limits",
    [
        None,
        {},
        {"per_second": 5},
        {"per_second": 0.5, "burst_size": 1},
        {"enabled": False, "per_second": 0, "burst_size": 0, "max_retry": 0, "max_backoff_sec": 0},
        {"max_events": 1000, "per_seconds": 1},
        {"max_retry": 100, "batch_size": 1},
    ],
)
def test_route_writes_accept_usable_limits(limits: dict | None) -> None:
    assert RouteCreate(stream_id=1, destination_id=1, rate_limit_json=limits).rate_limit_json == limits


def test_rate_without_burst_paces_one_event_at_a_time_and_burst_alone_does_not_pace() -> None:
    paced = udp_paced_destination_config("SYSLOG_TCP", {}, {"per_second": 5}, 7)
    assert paced["_route_udp_event_rate"] == {"route_id": 7, "per_second": 5, "burst_size": 1}
    assert udp_paced_destination_config("SYSLOG_TCP", {}, {"burst_size": 5}, 7) == {}


def _route(db: Session, stream_id: int, name: str | None, *, enabled: bool = True) -> int:
    destination = Destination(
        name=f"dest-{name}", destination_type="WEBHOOK_POST", config_json={}, rate_limit_json={}, enabled=True
    )
    db.add(destination)
    db.flush()
    route = Route(
        stream_id=stream_id, destination_id=destination.id, name=name, enabled=enabled,
        failure_policy="LOG_AND_CONTINUE", formatter_config_json={}, rate_limit_json={},
    )
    db.add(route)
    db.flush()
    return int(route.id)


def _own_rule(db: Session, route_id: int, path: str) -> None:
    db.add(RouteProtectionRule(
        route_id=route_id, field_path=path, sensitivity_class="pii",
        protection_mode=PROTECTION_MODE_FULL_MASK, enabled=True,
    ))


def test_routes_with_their_own_rules_are_named_when_they_lack_the_protected_field(db_session: Session) -> None:
    stream_id = _seed_stream(db_session)
    _route(db_session, stream_id, "inherits")
    lacking = _route(db_session, stream_id, "own rules")
    unnamed = _route(db_session, stream_id, None)
    covered = _route(db_session, stream_id, "parent object")
    off = _route(db_session, stream_id, "off", enabled=False)
    audit_only = _route(db_session, stream_id, "audit only")
    for route_id in (lacking, unnamed, off):
        _own_rule(db_session, route_id, "$.email")
    _own_rule(db_session, covered, "$.user")
    upsert_protection_rule_direct(
        db_session, stream_id=stream_id, field_path="$.user.dob", sensitivity_class="pii",
        protection_mode=PROTECTION_MODE_FULL_MASK, enabled=True, actor_username="operator",
    )
    stream = db_session.get(Stream, stream_id)
    stream.config_json = {"governance": {"route_overrides": [
        {"route_id": audit_only, "field_path": "$.user.dob", "protection_action": "audit_only", "enabled": True},
    ]}}
    db_session.commit()

    assert routes_not_protecting_field(db_session, stream_id=stream_id, field_path="$.user.dob") == [
        {"route_id": lacking, "name": "own rules"},
        {"route_id": unnamed, "name": f"Route #{unnamed}"},
        {"route_id": audit_only, "name": "audit only"},
    ]
