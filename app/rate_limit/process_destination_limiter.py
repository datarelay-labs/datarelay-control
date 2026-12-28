"""Destination rate limiter shared by runtime and replay (S4-15).

Event pacing (EPS / burst) holds for all processes of this host, see shared_pacing.
"""

from __future__ import annotations

from app.rate_limit.destination_limiter import DestinationRateLimiter
from app.rate_limit.shared_pacing import SharedRoutePacing

_shared_pacing = SharedRoutePacing()
_limiter = DestinationRateLimiter(_shared_pacing)


def get_process_destination_rate_limiter() -> DestinationRateLimiter:
    return _limiter


def reset_process_destination_rate_limiter_for_tests() -> None:
    global _limiter
    _shared_pacing.clear()
    _limiter = DestinationRateLimiter(_shared_pacing)
