"""A Classification floor raises the level that the Route stamped (BFS F-1906)."""

from __future__ import annotations

from typing import Any

from app.route_classification.stage import route_classification_stage
from app.runners.route_context import RouteEffectiveConfig, RouteRuntimeContext
from app.runners.route_context_builder import build_shared_batch_context

FLOOR = [{"route_id": 7, "classification_level": "RESTRICTED", "enabled": True}]


def _classify(events: list[dict[str, Any]], overrides: list[dict[str, Any]]) -> list[dict[str, Any]]:
    shared = build_shared_batch_context(
        stream_id=1,
        batch_id="b",
        runtime_stream={"id": 1, "field_mappings": {}, "enrichment": {}},
        extracted_events=events,
        sensitive_detection_result=None,
    )
    route = RouteRuntimeContext(
        route_id=7,
        stream_id=1,
        destination_id=3,
        route_name="r",
        route_type="WEBHOOK_POST",
        formatter={},
        delivery_policy={},
        rate_limit={},
        metadata={},
        effective_config=RouteEffectiveConfig(),
        enabled=True,
    )
    route.processing_state.current_events = events
    out, result, _ = route_classification_stage(route, shared, route_overrides=overrides)
    assert result is not None and result.override_applied is bool(overrides)
    return out


def test_floor_replaces_the_stamped_level() -> None:
    assert _classify([{"id": 1}, {"id": 2}], FLOOR) == [
        {"id": 1, "classification_level": "RESTRICTED"},
        {"id": 2, "classification_level": "RESTRICTED"},
    ]


def test_an_events_own_level_stays_next_to_the_floor() -> None:
    assert _classify([{"id": 1, "classification_level": "secret-a"}, {"id": 2}], FLOOR) == [
        {"id": 1, "classification_level": "secret-a", "classification_level_gdc": "RESTRICTED"},
        {"id": 2, "classification_level": "RESTRICTED"},
    ]


def test_without_a_floor_one_level_is_stamped() -> None:
    (event,) = _classify([{"id": 1}], [])
    assert set(event) == {"id", "classification_level"}
