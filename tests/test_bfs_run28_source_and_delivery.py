"""BFS run 28: source files that cannot be read, Route outcomes and field rows (F-2819, F-2820, F-2826, F-2832, F-2837)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.logs.models import DeliveryLog
from app.logs.repository import page_delivery_logs, search_delivery_logs
from app.routes.models import Route
from app.runners.stream_loader import load_stream_context
from app.runners.stream_runner import StreamRunner
from app.runtime.metrics_service import build_stream_runtime_metrics
from app.runtime.transform_validation import TransformConfigError, assert_transform_can_run, field_mapping_problems
from app.sources.adapters.s3_object_polling import S3ObjectPollingAdapter
from tests.test_s3_stream_runner_checkpoint import _AllowAllLimiter, _FakeWebhookSender, _seed_s3_stream

NOW = datetime.now(timezone.utc)


class _S3Client:
    def __init__(self, objects: dict[str, str]) -> None:
        self.objects = objects

    def list_objects_v2(self, **_kw: Any) -> dict[str, Any]:
        return {
            "Contents": [
                {"Key": key, "LastModified": NOW + timedelta(seconds=n), "ETag": '"e"', "Size": len(body)}
                for n, (key, body) in enumerate(self.objects.items())
            ],
            "IsTruncated": False,
        }

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 - boto3 names
        import io

        return {"Body": io.BytesIO(self.objects[Key].encode())}


def _use_s3(monkeypatch: pytest.MonkeyPatch, objects: dict[str, str]) -> None:
    client = _S3Client(objects)
    session = type("_Session", (), {"client": lambda self, *a, **k: client})()
    monkeypatch.setattr("app.sources.adapters.s3_object_polling.boto3.session.Session", lambda **_kw: session)


def test_an_unreadable_s3_object_is_named_in_logs_and_runtime(monkeypatch: pytest.MonkeyPatch, db_session: Session) -> None:
    """F-2820: four good objects were delivered and the broken fifth was never mentioned."""

    _use_s3(monkeypatch, {"p/good.json": '{"id": "1", "message": "a"}', "p/bad-0005.json": '{"oid": broken'})
    sid = _seed_s3_stream(db_session)["stream_id"]
    runner = StreamRunner(
        source_limiter=_AllowAllLimiter(),  # type: ignore[arg-type]
        destination_limiter=_AllowAllLimiter(),  # type: ignore[arg-type]
        webhook_sender=_FakeWebhookSender(),  # type: ignore[arg-type]
    )
    summary = runner.run(load_stream_context(db_session, sid), db=db_session)
    assert summary["delivered_batch_event_count"] == 1

    row = db_session.query(DeliveryLog).filter_by(stream_id=sid, stage="source_item_skipped").one()
    assert row.level == "WARN"
    assert "p/bad-0005.json" in row.message and "line 1" in row.message
    shown = build_stream_runtime_metrics(db_session, sid).stream.skipped_source_files
    assert shown is not None and shown.count == 1
    assert "p/bad-0005.json" in shown.message


def test_a_backfill_of_s3_objects_goes_on_past_the_limit_per_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.sources.fetch_notes import collect_fetch_notes

    _use_s3(monkeypatch, {f"p/{n}.json": f'{{"id": "{n}"}}' for n in range(3)})
    source = {"endpoint_url": "http://x", "bucket": "b", "access_key": "k", "secret_key": "s"}
    window = {
        "max_objects_per_run": 2,
        "gdc_replay_start_iso": (NOW - timedelta(hours=1)).isoformat(),
        "gdc_replay_end_iso": (NOW + timedelta(hours=1)).isoformat(),
    }
    with collect_fetch_notes() as notes:
        assert len(S3ObjectPollingAdapter().fetch(source, window, None)) == 2
    assert notes.more_from == NOW + timedelta(seconds=1)


@pytest.mark.parametrize("path", ["$.[[x", "$.a b"])
def test_a_field_row_with_an_invalid_jsonpath_is_refused_at_save_and_start(path: str) -> None:
    """F-2826: it was saved and started, then every post failed for every Route."""

    with pytest.raises(TransformConfigError, match='Field "who": Invalid JSONPath'):
        assert_transform_can_run(field_mappings={"ok": "$.a", "who": path})
    assert field_mapping_problems({"who": path})


@pytest.mark.parametrize("path", ["$.items[*].sku", "$..sku", "$.items[0:2].sku", "$.item.*"])
def test_a_field_row_that_selects_several_values_is_refused_at_save(path: str) -> None:
    """F-2832: only the first value was delivered. A Stream saved earlier keeps starting."""

    with pytest.raises(TransformConfigError, match="selects several values"):
        assert_transform_can_run(field_mappings={"skus": path})
    assert field_mapping_problems({"skus": path}) == []


@pytest.mark.parametrize("path", ["$.items[0].sku", "$['a*b']", "$['x:y'].z", "$.a", "$['@odata.type']"])
def test_ordinary_paths_are_accepted(path: str) -> None:
    assert_transform_can_run(field_mappings={"f": path})


def _log(stream_id: int, route: Route, stage: str, at: datetime, *, destination: bool) -> DeliveryLog:
    failed = stage.endswith("failed")
    return DeliveryLog(
        stream_id=stream_id,
        route_id=route.id,
        destination_id=route.destination_id if destination else None,
        stage=stage,
        level="ERROR" if failed else "INFO",
        status="FAILED" if failed else "OK",
        message="m",
        payload_sample={"event_count": 1},
        created_at=at,
    )


def test_retry_outcomes_are_found_by_destination(db_session: Session) -> None:
    """F-2837: links with a Destination dropped the rows that say the retries were given up."""

    sid = _seed_s3_stream(db_session)["stream_id"]
    route = db_session.query(Route).filter_by(stream_id=sid).one()
    at = datetime.now(timezone.utc)
    db_session.add_all(
        [
            _log(sid, route, "route_send_failed", at, destination=True),
            _log(sid, route, "route_retry_failed", at, destination=False),
        ]
    )
    db_session.commit()
    dest = int(route.destination_id)
    for rows in (
        page_delivery_logs(db_session, limit=10, destination_id=dest, stream_id=sid),
        search_delivery_logs(db_session, limit=10, destination_id=dest, stream_id=sid),
    ):
        assert {row.stage: row.destination_id for row in rows} == {"route_send_failed": dest, "route_retry_failed": dest}
    assert page_delivery_logs(db_session, limit=10, destination_id=dest + 9999, stream_id=sid) == []


def test_the_newest_failure_of_a_route_counts_before_its_snapshot_is_refreshed(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-2819: counts and Route snapshots are refreshed apart, so a fresh failure looked recovered."""

    from app.logs.aggregates import latest_route_outcome_times

    sid = _seed_s3_stream(db_session)["stream_id"]
    route = db_session.query(Route).filter_by(stream_id=sid).one()
    at = datetime.now(timezone.utc) - timedelta(minutes=2)
    db_session.add_all(
        [
            _log(sid, route, "route_send_success", at, destination=True),
            _log(sid, route, "route_send_failed", at + timedelta(minutes=1), destination=True),
        ]
    )
    db_session.commit()
    ok, failed = latest_route_outcome_times(
        db_session, stream_id=sid, route_ids=[route.id], since=at - timedelta(minutes=1)
    )[route.id]
    assert failed > ok
