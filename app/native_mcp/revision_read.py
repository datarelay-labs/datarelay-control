"""Bounded product configuration history projection and non-mutating preview."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select

from app.checkpoints.models import Checkpoint
from app.config_concurrency import as_utc
from app.connectors.source_reference import PositiveId
from app.native_mcp.inventory import PageOffset, PageSize
from app.native_mcp.revision_rollback import RollbackDraft, preview_scalar_rollback
from app.native_mcp.topology_plan import TopologyRejected
from app.platform_admin.config_rollback_service import current_entity_config_version
from app.platform_admin.models import PlatformConfigVersion
from app.platform_admin.repository import count_config_versions
from app.routes.models import Route
from app.streams.models import Stream

EntityType = Literal["STREAM_CONFIG", "ROUTE_CONFIG"]
ScalarField = Literal["polling_interval", "failure_policy"]


class RevisionRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    entity_type: EntityType
    entity_id: PositiveId
    stream_id: PositiveId
    offset: PageOffset = 0
    limit: PageSize = 20


class RevisionItem(BaseModel):
    row_id: int
    version: int
    changed_at: datetime
    before_available: bool
    after_available: bool


class RevisionPage(BaseModel):
    entity_type: EntityType
    entity_id: int
    stream_id: int
    current_version: int | None
    current_updated_at: datetime
    supported_restore_field: ScalarField
    items: list[RevisionItem]
    total: int
    next_offset: int | None


class ScalarRollbackPreview(BaseModel):
    entity_type: EntityType
    entity_id: int
    stream_id: int
    source_version: int
    expected_version: int
    field: ScalarField
    before: int | str
    after: int | str
    # Positive preview is neither approval nor a general snapshot restore.
    executable: Literal[False] = False
    persisted: Literal[False] = False
    checkpoint_advanced: Literal[False] = False


def read_revisions(db, query: RevisionRead):
    if type(query) is not RevisionRead:
        raise TopologyRejected("REVISION_QUERY_REQUIRED")
    query = RevisionRead.model_validate(query.model_dump())
    stream = db.get(Stream, query.stream_id)
    row = stream if query.entity_type == "STREAM_CONFIG" else db.get(Route, query.entity_id)
    if stream is None or row is None or row.id != query.entity_id or (
            query.entity_type == "ROUTE_CONFIG" and row.stream_id != query.stream_id):
        raise TopologyRejected("REVISION_ENTITY_CONTEXT_MISMATCH")
    # Existing history, ordered by the authoritative monotonic version;
    # only metadata columns and null flags are selected, never raw snapshots.
    model = PlatformConfigVersion
    rows = db.execute(select(model.id, model.version, model.created_at,
        func.coalesce(func.jsonb_typeof(model.snapshot_before_json) == "object", False),
        func.coalesce(func.jsonb_typeof(model.snapshot_after_json) == "object", False))
        .where(model.entity_type == query.entity_type, model.entity_id == query.entity_id)
        .order_by(model.version.desc()).offset(query.offset).limit(query.limit)).all()
    total = count_config_versions(db, entity_type=query.entity_type, entity_id=query.entity_id)
    if len(rows) != min(query.limit, max(0, total - query.offset)):
        raise TopologyRejected("REVISION_PAGE_CHANGED")
    end = query.offset + len(rows)
    return RevisionPage(entity_type=query.entity_type, entity_id=query.entity_id,
        stream_id=query.stream_id, current_version=current_entity_config_version(
            db, entity_type=query.entity_type, entity_id=query.entity_id),
        current_updated_at=as_utc(row.updated_at),
        supported_restore_field="polling_interval" if query.entity_type == "STREAM_CONFIG" else "failure_policy",
        items=[RevisionItem(row_id=r[0], version=r[1], changed_at=r[2],
                            before_available=r[3], after_available=r[4]) for r in rows],
        total=total, next_offset=end if end < total else None)


def read_rollback_preview(db, draft: RollbackDraft):
    version, change = preview_scalar_rollback(db, draft)
    return ScalarRollbackPreview(entity_type=draft.entity_type, entity_id=draft.entity_id,
        stream_id=draft.stream_id, source_version=version, expected_version=draft.expected_version,
        field=change.field, before=change.before, after=change.after)


class CheckpointRevisionRead(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    stream_id: PositiveId
    checkpoint_id: int | None
    updated_at: datetime | None


def read_checkpoint_revision(db, stream_id):
    if type(stream_id) is not int or not 1 <= stream_id <= 2147483647:
        raise TopologyRejected("CHECKPOINT_REFERENCE_REQUIRED")
    if db.scalar(select(Stream.id).where(Stream.id == stream_id)) is None:
        raise TopologyRejected("CHECKPOINT_REFERENCE_REQUIRED")
    row = db.execute(select(Checkpoint.id, Checkpoint.updated_at)
        .where(Checkpoint.stream_id == stream_id)).one_or_none()
    return CheckpointRevisionRead(stream_id=stream_id,
        checkpoint_id=row.id if row is not None else None,
        updated_at=as_utc(row.updated_at) if row is not None else None)
