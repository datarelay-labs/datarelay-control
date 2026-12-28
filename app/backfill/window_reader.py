"""Reads a backfill window page by page until its end (F-2816).

One run fetches one page. An HTTP API with a page limit, or a source with a limit per run, holds more of the
window than that, so the run is repeated from the last time read until nothing new comes back. Where the source
offers no way to go on, the result says up to which time the window was read.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from app.backfill.http_window import request_can_continue

MAX_PAGES = 1000
_BUSY_RETRIES = 30
_BUSY_WAIT_SEC = 2.0
_RATE_LIMIT_RETRIES = 3
# Only events at the boundary come back on the next page.
_REMEMBERED_PAGES = 3

_SUM_KEYS = (
    "extracted_event_count",
    "delivered_batch_event_count",
    "skipped_delivery_count",
    "backfill_confirmed_route_event_count",
)
_MAX_KEYS = (
    "route_delivery_failure_count",
    "route_delivery_success_count",
    "policy_withheld_route_count",
    "backfill_unavailable_route_count",
    "backfill_dynamic_failure_count",
    "events_outside_window",
)


@dataclass(slots=True)
class WindowResult:
    summary: dict[str, Any]
    pages: int = 1
    # Plain words why the rest of the window was not read; None when it was read to its end.
    unread_reason: str | None = None
    read_until: datetime | None = None


def _moment(epoch_ms: int) -> datetime:
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=epoch_ms)


def _utc(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc) if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _merge(total: dict[str, Any], page: dict[str, Any]) -> None:
    for key in _SUM_KEYS:
        if page.get(key) is not None:
            total[key] = int(total.get(key) or 0) + int(page[key])
    for key in _MAX_KEYS:
        if page.get(key) is not None:
            total[key] = max(int(total.get(key) or 0), int(page[key]))
    duplicates = int((page.get("dedup_summary") or {}).get("duplicate_events") or 0)
    if duplicates:
        dedup = dict(total.get("dedup_summary") or {})
        dedup["duplicate_events"] = int(dedup.get("duplicate_events") or 0) + duplicates
        total["dedup_summary"] = dedup
    total["partial_success"] = bool(total.get("partial_success")) or bool(page.get("partial_success"))
    # "no events" of the last page is the normal end, a real outcome of any page wins.
    if page.get("outcome") != "no_events":
        total["outcome"] = page.get("outcome")


def _next_window(
    page: dict[str, Any], start: datetime, end: datetime, stream_config: dict[str, Any], first_size: int
) -> tuple[datetime, datetime] | str | None:
    """The rest of the window, a reason why it cannot be read, or None when nothing is left."""

    if page["row_limit"]:
        return f"The window holds more than {page['row_limit']} rows, the limit per run of this Stream."
    if not page["http"]:
        more_from = page["more_from"]
        if more_from is None:
            return None
        if page["new"] > 0 or _utc(more_from) > _utc(start):
            return more_from, end
        return "More files share one time than the limit per run of this Stream allows."
    times = page["read_times"]
    can_move_start, can_move_end = request_can_continue(stream_config)
    if not times or not can_move_start:
        return None
    newest_first = times[0] > times[-1]
    low, high = min(times), max(times)
    if page["new"] == 0:
        if page["in_window"] > 1 and page["in_window"] >= first_size and low == high:
            return "More events share one time than the API returns in one answer."
        return None
    if newest_first:
        if not can_move_end or _moment(low) <= _utc(start):
            return None
        return start, _moment(low)
    if _moment(high) >= _utc(end):
        return None
    return _moment(high), end


def read_window(
    run_page: Callable[[Any], dict[str, Any]],
    ctx: Any,
    *,
    cancelled: Callable[[], bool],
    sleep: Callable[[float], None] = time.sleep,
) -> WindowResult:
    stream = ctx.stream if isinstance(ctx.stream, dict) else {}
    stream_config = dict(stream.get("stream_config") or {})
    rate_limit = stream.get("rate_limit_json") or {}
    summary = run_page(ctx)
    result = WindowResult(summary=summary)
    page = summary.get("window_page")
    if not isinstance(page, dict):
        return result
    total: dict[str, Any] = dict(summary)
    total.pop("window_page", None)
    result.summary = total
    first_size = int(page["in_window"])
    seen: deque[list[str]] = deque(maxlen=_REMEMBERED_PAGES)
    start, end = ctx.replay_start, ctx.replay_end
    last_read: datetime | None = None

    while True:
        if page["read_times"]:
            last_read = min(_moment(max(page["read_times"])), _utc(end))
        elif page["more_from"] is not None:
            last_read = _utc(page["more_from"])
        result.read_until = last_read
        rest = _next_window(page, start, end, stream_config, first_size)
        if rest is None:
            return result
        if isinstance(rest, str):
            result.unread_reason = rest
            return result
        if summary.get("route_delivery_failure_count") and not summary.get("route_delivery_success_count"):
            result.unread_reason = "Delivery failed, so the rest was not read."
            return result
        if result.pages >= MAX_PAGES:
            result.unread_reason = f"The backfill stops after {MAX_PAGES} pages."
            return result
        seen.append(page["identities"])
        start, end = rest
        if cancelled():
            return result
        next_ctx = replace(
            ctx,
            replay_start=start,
            replay_end=end,
            replay_seen=frozenset(item for identities in seen for item in identities),
        )
        summary = _run_when_free(run_page, next_ctx, rate_limit, cancelled=cancelled, sleep=sleep)
        if summary.get("outcome") in ("skipped_lock", "source_rate_limited"):
            result.unread_reason = (
                "The Stream was busy with another run."
                if summary.get("outcome") == "skipped_lock"
                else "The request limit of the source was reached."
            )
            return result
        result.pages += 1
        _merge(total, summary)
        page = summary.get("window_page")
        if not isinstance(page, dict):
            return result


def _run_when_free(
    run_page: Callable[[Any], dict[str, Any]],
    ctx: Any,
    rate_limit: dict[str, Any],
    *,
    cancelled: Callable[[], bool],
    sleep: Callable[[float], None],
) -> dict[str, Any]:
    """The polling run of the Stream or its source limit may hold a page back for a moment: wait for it."""

    busy = limited = 0
    while True:
        summary = run_page(ctx)
        outcome = summary.get("outcome")
        if cancelled():
            return summary
        if outcome == "skipped_lock" and busy < _BUSY_RETRIES:
            busy += 1
            sleep(_BUSY_WAIT_SEC)
        elif outcome == "source_rate_limited" and limited < _RATE_LIMIT_RETRIES:
            limited += 1
            sleep(min(300.0, max(0.1, float(rate_limit.get("per_seconds") or 1))))
        else:
            return summary
