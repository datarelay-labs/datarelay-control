"""Runtime-only UDP datagram pacing configuration at the destination boundary.

The StreamRunner selects a Route and forwards its effective config without
embedding destination-type branches in the central delivery orchestrator.
"""

from __future__ import annotations

from typing import Any

# Destination types whose adapter paces each event by the Route's per_second/burst_size.
PACED_DESTINATION_TYPES = frozenset({"SYSLOG_UDP", "SYSLOG_TCP"})


def udp_paced_destination_config(
    destination_type: str,
    config: dict[str, Any],
    rate_limit: dict[str, Any],
    route_key: int,
) -> dict[str, Any]:
    """Carry a UDP event-rate hint to the existing adapter, without persisting it.

    Legacy max_events/per_seconds continues to use batch admission. UI
    per_second/burst_size instead paces individual SYSLOG_UDP datagrams.
    """
    result = dict(config)
    result.pop("_route_udp_event_rate", None)
    # Syslog TCP sends one message at a time too, so it is paced the same way (BFS F-702).
    if destination_type in PACED_DESTINATION_TYPES and rate_limit.get("enabled") is not False:
        # Both fields are optional in the editors: no rate means no pacing, and a rate
        # without a burst sends one event at a time (BFS F-2402).
        if rate_limit.get("per_second") is not None:
            burst = rate_limit.get("burst_size")
            result["_route_udp_event_rate"] = {
                "route_id": route_key,
                "per_second": rate_limit.get("per_second"),
                "burst_size": 1 if burst is None else burst,
            }
    return result
