"""Checks a Route's delivery limits before they are saved (BFS F-2402)."""

from __future__ import annotations

import math
from typing import Any

MAX_RETRY_CEILING = 100


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def route_rate_limit_error(rate_limit: dict[str, Any] | None) -> str | None:
    """Say what is wrong with the limits of a Route, or None when they can be used.

    Without this check a Route was saved with 0 events per second or a burst without a
    rate, and every event on it then failed at delivery.
    """

    if not rate_limit:
        return None
    if rate_limit.get("enabled") is not False:
        rate, burst = rate_limit.get("per_second"), rate_limit.get("burst_size")
        if rate is not None and not (_number(rate) or 0) > 0:
            return "Events per second must be greater than 0. Leave it empty for no rate limit."
        if burst is not None:
            value = _number(burst)
            if value is None or value < 1 or not value.is_integer():
                return "Burst must be a whole number of 1 or more."
            if rate is None:
                return "Burst needs an events per second value. Enter one, or leave Burst empty."
    retries = rate_limit.get("max_retry")
    if retries is not None:
        value = _number(retries)
        if value is None or not value.is_integer() or not 0 <= value <= MAX_RETRY_CEILING:
            return f"Max Retry must be a whole number from 0 to {MAX_RETRY_CEILING}."
    for key, label in (
        ("initial_backoff_sec", "Initial Backoff"),
        ("max_backoff_sec", "Max Backoff"),
        ("max_delivery_time_sec", "Max Delivery Time"),
    ):
        seconds = rate_limit.get(key)
        if seconds is not None and ((value := _number(seconds)) is None or value < 0):
            return f"{label} must be 0 or more seconds."
    batch = rate_limit.get("batch_size")
    if batch is not None:
        value = _number(batch)
        if value is None or value < 1 or not value.is_integer():
            return "Batch Size must be a whole number of 1 or more."
    return None
