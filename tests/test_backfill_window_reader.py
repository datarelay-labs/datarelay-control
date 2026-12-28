"""F-2816: a backfill read the first page of its window only and still said COMPLETED."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.streams.models import Stream
from tests.test_backfill_replay import _reset_coordinator, _seed_stream_runtime, client  # noqa: F401 - fixtures
from tests.test_stream_runner_e2e import _build_runner, _FakeWebhookSender

START = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)


def _parse(raw: str) -> datetime:
    return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))


class _PagedApi:
    """GET /orders?since=..&until=..&limit=N, as an API with a page limit answers it."""

    def __init__(self, items: list[dict[str, Any]], *, limit: int, newest_first: bool = False) -> None:
        self.items, self.limit, self.newest_first = items, limit, newest_first
        self.calls = 0

    def fetch(self, _source: Any, _stream: Any, checkpoint: Any) -> Any:
        self.calls += 1
        low, high = _parse(checkpoint["gdc_backfill_start_iso"]), _parse(checkpoint["gdc_backfill_end_iso"])
        hits = sorted((i for i in self.items if low <= _parse(i["at"]) <= high), key=lambda i: (i["at"], i["id"]))
        if self.newest_first:
            hits.reverse()
        return {"items": hits[: self.limit]}


def _orders(count: int, *, step_seconds: int = 10) -> list[dict[str, Any]]:
    return [
        {"id": f"o{n:03d}", "message": "m", "at": (START + timedelta(seconds=n * step_seconds)).isoformat()}
        for n in range(count)
    ]


def _run(monkeypatch, client, db_session, api: Any, *, fail: bool = False, dry_run: bool = False):
    seed = _seed_stream_runtime(db_session, failure_policies=["LOG_AND_CONTINUE"])
    stream = db_session.get(Stream, seed["stream_id"])
    stream.config_json = {
        **(stream.config_json or {}),
        "event_array_path": "$.items",
        "params": {"since": "{{start_ts}}", "until": "{{end_ts}}", "limit": "20"},
        "checkpoint": {"cursor_path": "$.at"},
    }
    db_session.commit()
    sender = _FakeWebhookSender()
    if fail:
        from app.destinations.models import Destination

        sender = _FakeWebhookSender(
            fail_urls={db_session.get(Destination, seed["destination_ids"][0]).config_json["url"]}
        )
    runner = _build_runner(poller=api, webhook_sender=sender)
    monkeypatch.setattr("app.backfill.worker.StreamRunner", lambda: runner)
    res = client.post(
        "/api/v1/backfill/replay",
        json={
            "stream_id": seed["stream_id"],
            "start_time": START.isoformat(),
            "end_time": (START + timedelta(hours=1)).isoformat(),
            "dry_run": dry_run,
        },
    )
    assert res.status_code == 201, res.text
    sent = [event for call in sender.calls for event in (call["events"] if isinstance(call, dict) else call[0])]
    return res.json(), [e.get("event_id") or e.get("id") for e in sent]


@pytest.mark.parametrize("newest_first", [False, True])
def test_every_page_of_the_window_is_read_once(monkeypatch, client, db_session, newest_first) -> None:
    api = _PagedApi(_orders(36), limit=20, newest_first=newest_first)
    job, sent = _run(monkeypatch, client, db_session, api)
    assert job["status"] == "COMPLETED", job
    assert sorted(sent) == [f"o{n:03d}" for n in range(36)]
    assert job["delivery_summary_json"]["sent"] == 36
    assert job["delivery_summary_json"]["pages"] >= 2


def test_dry_run_counts_the_whole_window(monkeypatch, client, db_session) -> None:
    job, sent = _run(monkeypatch, client, db_session, _PagedApi(_orders(36), limit=20), dry_run=True)
    assert job["status"] == "COMPLETED"
    assert job["delivery_summary_json"]["skipped"] == 36
    assert sent == []


def test_a_window_that_cannot_be_read_further_is_not_completed(monkeypatch, client, db_session) -> None:
    """More events share one time than one answer holds: say so with the time reached."""

    job, sent = _run(monkeypatch, client, db_session, _PagedApi(_orders(30, step_seconds=0), limit=20))
    assert len(sent) == 20
    assert job["status"] == "FAILED"
    assert job["delivery_summary_json"]["status"] == "window_not_read"
    assert "not read to its end" in job["error_summary"] and "2026-12-20 10:00:00 UTC" in job["error_summary"]


def test_a_dead_destination_stops_the_backfill_and_names_the_rest(monkeypatch, client, db_session) -> None:
    api = _PagedApi(_orders(60), limit=20)
    job, _sent = _run(monkeypatch, client, db_session, api, fail=True)
    assert api.calls == 1
    assert job["status"] == "FAILED"
    assert "the rest was not read" in job["error_summary"]


def test_a_database_window_larger_than_the_row_limit_is_reported() -> None:
    from types import SimpleNamespace

    from app.backfill.window_reader import read_window

    page = {"http": False, "read_times": [], "in_window": 100, "new": 100, "identities": [], "more_from": None, "row_limit": 100}
    ctx = SimpleNamespace(stream={}, replay_start=START, replay_end=START + timedelta(hours=1))
    result = read_window(lambda _ctx: {"outcome": "completed", "window_page": page}, ctx, cancelled=lambda: False)
    assert "more than 100 rows" in str(result.unread_reason)
    assert "window_page" not in result.summary
