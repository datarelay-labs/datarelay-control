"""One reading of a committed ``run_complete`` row for every runtime view."""

from __future__ import annotations

from typing import Any, Literal, NamedTuple

RunStatus = Literal["SUCCESS", "PARTIAL", "FAILED", "HELD", "NO_EVENTS"]


class RunOutcome(NamedTuple):
    status: RunStatus
    events: int
    delivered: int
    failed: int
    held: int
    duration_ms: int


def _count(payload: dict[str, Any], key: str) -> int:
    try:
        return max(0, int(payload.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def run_outcome(payload: dict[str, Any], *, input_events: int) -> RunOutcome:
    """Tell a policy hold from a failure (BFS F-1408).

    A protection or schema policy that holds an event is a decision, not an error: no Destination
    refused anything. Rows written before the counts existed keep the old reading.
    """

    delivered = _count(payload, "success_events") or _count(payload, "delivered_event_count")
    missing = max(0, input_events - delivered)
    withheld_routes = _count(payload, "policy_withheld_route_count")
    held_only = withheld_routes > 0 and _count(payload, "route_delivery_failure_count") == 0
    held = missing if held_only else 0
    status: RunStatus
    if input_events <= 0:
        status = "NO_EVENTS"
    elif delivered >= input_events:
        status = "SUCCESS"
    elif delivered > 0:
        status = "PARTIAL"
    elif held_only:
        status = "HELD"
    else:
        status = "FAILED"
    return RunOutcome(status, input_events, delivered, missing - held, held, _count(payload, "run_duration_ms"))
