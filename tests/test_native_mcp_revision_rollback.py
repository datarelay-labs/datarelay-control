"""Isolated product history rollback; no public mutation authority."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.auth.role_guard import AuthContext
from app.checkpoints.models import Checkpoint
from app.config_concurrency import as_utc
from app.native_mcp.revision_rollback import (
    RollbackDraft, review_scalar_rollback, apply_reviewed_scalar_rollback,
    read_scalar_rollback_receipt, read_scalar_rollback_receipt_by_reference,
)
from app.native_mcp.topology_plan import TopologyRejected
from app.platform_admin.models import PlatformConfigVersion
from app.routes.models import Route
from app.routes.schemas import RouteUpdate
from app.routes.service import stage_route_update
from app.runners import stream_runtime_lock
from app.streams.models import Stream
from app.streams.schemas import StreamUpdate
from app.streams.service import stage_stream_update
from tests.test_native_mcp_topology_transaction import fixture_request
from tests.test_stream_runner_e2e import _seed_stream_runtime


def admin_request():
    request = fixture_request()
    # Isolated product role fixture; not a real JWT or live authority.
    request.state.auth = AuthContext(username="fixture-admin", role="ADMINISTRATOR",
                                     source="dev_header", user_id=125)
    return request


def prepare(db, kind):
    seed = _seed_stream_runtime(db)
    sid = seed["stream_id"]
    stream = db.get(Stream, sid)
    stream.enabled, stream.status = False, "STOPPED"
    db.commit()
    factory = sessionmaker(bind=db.get_bind(), autoflush=False)
    request = admin_request()
    eid = sid if kind == "STREAM_CONFIG" else seed["route_ids"][0]
    with factory.begin() as tx:
        if kind == "STREAM_CONFIG":
            row = tx.get(Stream, eid)
            stage_stream_update(tx, eid, StreamUpdate(
                expected_updated_at=as_utc(row.updated_at), polling_interval=300), request)
        else:
            row = tx.get(Route, eid)
            stage_route_update(tx, eid, RouteUpdate(
                expected_updated_at=as_utc(row.updated_at), failure_policy="PAUSE_STREAM_ON_FAILURE"), request)
        hist = tx.scalar(select(PlatformConfigVersion).where(
            PlatformConfigVersion.entity_type == kind, PlatformConfigVersion.entity_id == eid
        ).order_by(PlatformConfigVersion.version.desc()).limit(1))
        draft = RollbackDraft(entity_type=kind, entity_id=eid, stream_id=sid,
            source_version_row_id=hist.id, expected_version=hist.version,
            expected_updated_at=as_utc(row.updated_at), target="before")
    return factory, draft, request


def checkpoint(factory, sid):
    with factory() as db:
        cp = db.scalar(select(Checkpoint).where(Checkpoint.stream_id == sid))
        return cp.id, cp.updated_at, cp.checkpoint_value_json


@pytest.mark.parametrize("kind", ["STREAM_CONFIG", "ROUTE_CONFIG"])
def test_scalar_rollback_new_revision_and_checkpoint(db_session, kind):
    factory, draft, request = prepare(db_session, kind)
    before = checkpoint(factory, draft.stream_id)
    review = review_scalar_rollback(factory, draft, request=request)
    assert len(review.changes) == 1 and not review.persisted
    assert read_scalar_rollback_receipt(factory, draft, request=request, review=review) is None
    receipt = apply_reviewed_scalar_rollback(factory, draft, request=request, review=review)
    assert receipt.new_version > draft.expected_version and not receipt.activated
    assert read_scalar_rollback_receipt(factory, draft, request=admin_request(), review=review) == receipt
    # A fresh session factory has no process-local review object.
    recreated_factory = sessionmaker(bind=factory.kw["bind"], autoflush=False)
    assert read_scalar_rollback_receipt_by_reference(recreated_factory, draft,
        request=admin_request(), fingerprint=receipt.review_fingerprint) == receipt
    with pytest.raises(TopologyRejected, match="RECEIPT_MISMATCH"):
        read_scalar_rollback_receipt_by_reference(recreated_factory,
            draft.model_copy(update={"target":"after"}), request=admin_request(),
            fingerprint=receipt.review_fingerprint)
    with factory() as db:
        stream = db.get(Stream, draft.stream_id)
        assert not stream.enabled and stream.status == "STOPPED"
        row = stream if kind == "STREAM_CONFIG" else db.get(Route, draft.entity_id)
        assert getattr(row, review.changes[0].field) == review.changes[0].after
    with pytest.raises(TopologyRejected, match="REVISION_STALE"):
        apply_reviewed_scalar_rollback(factory, draft, request=request, review=review)
    assert checkpoint(factory, draft.stream_id) == before


def test_live_edit_and_active_runtime_rejected(db_session):
    factory, draft, request = prepare(db_session, "STREAM_CONFIG")
    review = review_scalar_rollback(factory, draft, request=request)
    assert stream_runtime_lock.try_acquire("run", draft.stream_id)
    try:
        with pytest.raises(TopologyRejected, match="RUNTIME_ACTIVE"):
            apply_reviewed_scalar_rollback(factory, draft, request=request, review=review)
    finally:
        stream_runtime_lock.release("run", draft.stream_id)
    with factory.begin() as db:
        db.get(Stream, draft.entity_id).updated_at += timedelta(seconds=1)
    with pytest.raises(TopologyRejected, match="REVISION_STALE"):
        apply_reviewed_scalar_rollback(factory, draft, request=request, review=review)


def test_history_tamper_rejected(db_session):
    factory, draft, request = prepare(db_session, "STREAM_CONFIG")
    review = review_scalar_rollback(factory, draft, request=request)
    with factory.begin() as db:
        row = db.get(PlatformConfigVersion, draft.source_version_row_id)
        row.snapshot_before_json = {**row.snapshot_before_json, "polling_interval": 120}
    with pytest.raises(TopologyRejected, match="REVIEW_CONTENT_CHANGED"):
        apply_reviewed_scalar_rollback(factory, draft, request=request, review=review)


def test_audit_failure_rolls_back_product_update(db_session):
    factory, draft, request = prepare(db_session, "STREAM_CONFIG")
    review = review_scalar_rollback(factory, draft, request=request)
    before = checkpoint(factory, draft.stream_id)
    from app.platform_admin import journal
    original = journal.record_audit_event
    def fail_receipt(*args, **kwargs):
        if kwargs.get("action") == "MCP_SCALAR_ROLLBACK_APPLIED":
            raise RuntimeError("fixture receipt failure")
        return original(*args, **kwargs)
    with patch("app.native_mcp.revision_rollback.journal.record_audit_event", side_effect=fail_receipt):
        with pytest.raises(TopologyRejected, match="OUTCOME_UNCONFIRMED"):
            apply_reviewed_scalar_rollback(factory, draft, request=request, review=review)
    with factory() as db:
        assert db.get(Stream, draft.entity_id).polling_interval == 300
        assert db.scalar(select(PlatformConfigVersion.version).where(
            PlatformConfigVersion.entity_type == draft.entity_type,
            PlatformConfigVersion.entity_id == draft.entity_id
        ).order_by(PlatformConfigVersion.version.desc()).limit(1)) == draft.expected_version
    assert checkpoint(factory, draft.stream_id) == before
    assert read_scalar_rollback_receipt(factory, draft, request=request, review=review) is None

def test_product_rollback_role_preserved(db_session):
    factory, draft, _ = prepare(db_session, "STREAM_CONFIG")
    request = fixture_request()
    review = review_scalar_rollback(factory, draft, request=request)
    with pytest.raises(TopologyRejected, match="ROLE_FORBIDDEN"):
        apply_reviewed_scalar_rollback(factory, draft, request=request, review=review)
    with factory() as db:
        assert db.get(Stream, draft.entity_id).polling_interval == 300


def test_concurrent_identical_rollback_commits_once(db_session):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    factory, draft, request = prepare(db_session, "STREAM_CONFIG")
    review = review_scalar_rollback(factory, draft, request=request)
    start = Barrier(2)
    def restore(_):
        start.wait(timeout=5)
        try:
            return apply_reviewed_scalar_rollback(factory, draft, request=admin_request(), review=review)
        except TopologyRejected as exc:
            assert "RUNTIME_ACTIVE" in str(exc) or "REVISION_STALE" in str(exc)
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(restore, range(2)))
    committed = [r for r in results if r is not None]
    assert len(committed) == 1
    assert read_scalar_rollback_receipt(factory, draft, request=admin_request(), review=review) == committed[0]
    with factory() as db:
        assert len(db.scalars(select(PlatformConfigVersion).where(
            PlatformConfigVersion.entity_type == draft.entity_type,
            PlatformConfigVersion.entity_id == draft.entity_id,
            PlatformConfigVersion.version > draft.expected_version)).all()) == 1
