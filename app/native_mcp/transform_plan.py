"""Internal revision-bound basic transform authoring, not public dispatch.

No new transform engine. Product UI schemas, save stages and effective
resolver remain the source of configuration and inheritance semantics.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Annotated, Literal

from fastapi import Request
from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from app.config_concurrency import as_utc
from app.connectors.models import Connector
from app.connectors.source_reference import (
    PositiveId, SavedHttpConnectorReference, require_current_http_reference,
)
from app.enrichments.models import Enrichment
from app.enrichers.rule_validation import is_valid_field_path
from app.mappers.full_event_mapping import FIELD_MAPPINGS_META_KEYS
from app.mappers.unmapped_policy import (UNMAPPED_FIELDS_POLICY_KEY, UNMAPPED_FIELD_POLICIES,
    get_unmapped_fields_policy)
from app.mappings.models import Mapping
from app.native_mcp.configuration_review import (
    ConfigurationReview, ConfigurationImpact, build_review, read_only_review, verify_review,
)
from app.native_mcp.topology_plan import DraftModel, MAX_DESTINATIONS, TopologyRejected
from app.native_mcp.topology_transaction import _lock_rows
from app.platform_admin import journal
from app.route_transform.models import RouteMapping, RouteEnrichment
from app.routes.models import Route
from app.runtime.control_service import (
    _assert_mapping_paths_relative_to_extracted_event, stage_runtime_mapping_ui_config,
)
from app.runtime.route_transform_service import (
    build_route_transform_effective, stage_route_mapping_ui_config, stage_route_enrichment_ui_config,
)
from app.runtime.schemas import (
    MappingUISaveRequest, MappingUISaveMappingPayload, MappingUISaveEnrichmentPayload,
    RouteMappingUISaveRequest, RouteMappingUISaveMappingPayload, RouteEnrichmentUISaveRequest,
)
from app.sources.models import Source
from app.streams.models import Stream
from app.streams.runtime_eligibility import is_stream_runtime_active

MAX_FIELDS = 64
FieldName = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$")]
MemberPath = Annotated[str, Field(pattern=r"^\$\.[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*){0,11}$", max_length=256)]
Scalar = str | bool | int | float | None
MappingFields = Annotated[dict[FieldName, MemberPath], Field(max_length=MAX_FIELDS)]
UnmappedFieldsPolicy = Literal["pass_through","drop_unmapped"]
EnrichmentFields = Annotated[dict[FieldName, Scalar], Field(max_length=MAX_FIELDS)]


def _basic_mapping(fields, *, saved=True):
    """Validate the existing basic mapping plus its one supported meta key."""
    if not isinstance(fields, dict):
        raise TopologyRejected("ADVANCED_TRANSFORM_REVIEW_REQUIRED")
    entries=dict(fields)
    if UNMAPPED_FIELDS_POLICY_KEY in entries:
        policy=entries.pop(UNMAPPED_FIELDS_POLICY_KEY)
        if (not saved or type(policy) is not str or policy not in UNMAPPED_FIELD_POLICIES
                or policy=="drop_unmapped" and not entries):
            raise TopologyRejected("ADVANCED_TRANSFORM_REVIEW_REQUIRED")
    if len(entries)>MAX_FIELDS:
        raise TopologyRejected("ADVANCED_TRANSFORM_REVIEW_REQUIRED")
    for name, path in entries.items():
        if (type(name) is not str or name in FIELD_MAPPINGS_META_KEYS
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,127}", name)
                or not is_valid_field_path(name)
                or type(path) is not str or len(path) > 256
                or not re.fullmatch(r"\$\.[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z_][A-Za-z0-9_-]*){0,11}", path)):
            raise TopologyRejected("ADVANCED_TRANSFORM_REVIEW_REQUIRED")
    return dict(fields)


def _compose_mapping(fields, policy, existing):
    """Omitted policy preserves a persisted explicit policy, not a reset."""
    previous=_basic_mapping(existing)
    if fields is None:
        entries={k:v for k,v in previous.items() if k!=UNMAPPED_FIELDS_POLICY_KEY}
    else:
        entries=_basic_mapping(fields,saved=False)
    chosen=policy if policy is not None else previous.get(UNMAPPED_FIELDS_POLICY_KEY)
    if chosen is not None:
        entries[UNMAPPED_FIELDS_POLICY_KEY]=chosen
    return _basic_mapping(entries)


def _basic_enrichment(fields):
    if not isinstance(fields, dict) or len(fields) > MAX_FIELDS:
        raise TopologyRejected("ADVANCED_TRANSFORM_REVIEW_REQUIRED")
    for key, value in fields.items():
        if (type(key) is not str or key in FIELD_MAPPINGS_META_KEYS
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,127}", key)
                or not is_valid_field_path(key)
                or (value is not None and type(value) not in (str, bool, int, float))
                or (type(value) is str and len(value) > 512)
                or (type(value) is int and abs(value) > 2**53-1)
                or (type(value) is float and not math.isfinite(value))):
            raise TopologyRejected("ADVANCED_TRANSFORM_REVIEW_REQUIRED")
    return dict(fields)


class RowRevision(DraftModel):
    # None on the containing reference means explicitly absent.
    row_id: PositiveId
    updated_at: AwareDatetime


class TransformRevision(DraftModel):
    mapping: RowRevision | None
    enrichment: RowRevision | None


class MappingOverride(DraftModel):
    mode: Literal["inherit", "replace"]
    fields: MappingFields | None = None
    unmapped_fields_policy: UnmappedFieldsPolicy | None = None

    @model_validator(mode="after")
    def shape(self):
        if self.mode=="inherit":
            if self.fields is not None or self.unmapped_fields_policy is not None:
                raise ValueError("inherit cannot include mapping fields or policy")
        elif self.fields is None:
            raise ValueError("explicit replacement fields required")
        if self.unmapped_fields_policy=="drop_unmapped" and not self.fields:
            raise ValueError("drop_unmapped requires mapped fields")
        return self


class StaticEnrichment(DraftModel):
    fields: EnrichmentFields
    override_policy: Literal["KEEP_EXISTING", "OVERRIDE", "ERROR_ON_CONFLICT"]


class EnrichmentOverride(DraftModel):
    mode: Literal["inherit", "replace"]
    config: StaticEnrichment | None = None

    @model_validator(mode="after")
    def shape(self):
        if (self.mode == "inherit") != (self.config is None):
            raise ValueError("explicit inherit or replacement required")
        return self


class RouteTransformEdit(DraftModel):
    route_id: PositiveId
    route_updated_at: AwareDatetime
    revision: TransformRevision
    mapping: MappingOverride | None = None
    enrichment: EnrichmentOverride | None = None


class TransformDraft(DraftModel):
    reference: SavedHttpConnectorReference
    stream_id: PositiveId
    stream_updated_at: AwareDatetime
    revision: TransformRevision
    global_mapping: MappingFields | None = None
    global_unmapped_fields_policy: UnmappedFieldsPolicy | None = None
    global_enrichment: StaticEnrichment | None = None
    # Complete inventory, including unchanged siblings, because global
    # settings affect every inheriting route.
    routes: Annotated[tuple[RouteTransformEdit, ...], Field(max_length=MAX_DESTINATIONS)]

    @model_validator(mode="after")
    def shape(self):
        if len({r.route_id for r in self.routes}) != len(self.routes):
            raise ValueError("duplicate route")
        if self.global_mapping is not None and not self.global_mapping and self.global_unmapped_fields_policy!="pass_through":
            raise ValueError("empty global mapping requires explicit pass_through")
        if (self.global_mapping is None and self.global_unmapped_fields_policy is None and self.global_enrichment is None
                and not any(r.mapping is not None or r.enrichment is not None for r in self.routes)):
            raise ValueError("explicit change required")
        return self


@dataclass(frozen=True, repr=False)
class PreparedRouteTransform:
    route_id: int
    mapping: RouteMappingUISaveRequest | None
    enrichment: RouteEnrichmentUISaveRequest | None


@dataclass(frozen=True, repr=False)
class PreparedTransform:
    stream_id: int
    global_payload: MappingUISaveRequest
    routes: tuple[PreparedRouteTransform, ...]


@dataclass(frozen=True)
class EffectiveTransformReceipt:
    route_id: int
    mapping_source: str
    enrichment_source: str
    processing_status: str
    mapping_count: int
    enrichment_count: int
    revision: TransformRevision
    unmapped_fields_policy: UnmappedFieldsPolicy = "pass_through"


@dataclass(frozen=True)
class TransformReceipt:
    stream_id: int
    revision: TransformRevision
    effective: tuple[EffectiveTransformReceipt, ...]
    persisted: bool = True
    activated: bool = False
    review_fingerprint: str | None = None


def _row(db, model, key, value, lock=False):
    stmt = select(model).where(key == value).execution_options(populate_existing=True)
    if lock:
        stmt = stmt.with_for_update()
    return db.execute(stmt).scalar_one_or_none()


def _revision(row):
    return None if row is None else RowRevision(row_id=row.id, updated_at=as_utc(row.updated_at))


def _transform_revision(mapping, enrichment):
    return TransformRevision(mapping=_revision(mapping), enrichment=_revision(enrichment))


def _check_revision(row, ref):
    if row is None and ref is None:
        return
    if (row is None or ref is None or row.id != ref.row_id
            or row.updated_at is None or as_utc(row.updated_at) != as_utc(ref.updated_at)):
        raise TopologyRejected("TRANSFORM_REVISION_STALE")


def _check_draft(draft):
    if type(draft) is not TransformDraft:
        raise TopologyRejected()
    return TransformDraft.model_validate(draft.model_dump())


def _inventory(db, draft, lock):
    stmt = select(Route).where(Route.stream_id == draft.stream_id).order_by(Route.id).limit(MAX_DESTINATIONS + 1)
    if lock:
        stmt = stmt.with_for_update()
    rows = db.execute(stmt.execution_options(populate_existing=True)).scalars().all()
    if [r.id for r in rows] != sorted(r.route_id for r in draft.routes):
        raise TopologyRejected("ROUTE_INVENTORY_CHANGED")
    return {r.id: r for r in rows}


def _enrichment_payload(config):
    return MappingUISaveEnrichmentPayload(enabled=True, enrichment=_basic_enrichment(config.fields),
                                          override_policy=config.override_policy)


def _validate_enrichment_row(row):
    if row is not None:
        _basic_enrichment(row.enrichment_json)
        if not row.enabled:
            raise TopologyRejected("DISABLED_ENRICHMENT_REVIEW_REQUIRED")


def _prepare(db, draft, *, lock):
    require_current_http_reference(db, draft.reference)
    stream = _row(db, Stream, Stream.id, draft.stream_id, lock)
    if (stream is None or stream.connector_id != draft.reference.connector_id
            or stream.source_id != draft.reference.source_id or stream.stream_type != draft.reference.source_type
            or as_utc(stream.updated_at) != as_utc(draft.stream_updated_at)):
        raise TopologyRejected()
    if stream.enabled or stream.status != "STOPPED":
        raise TopologyRejected("STOPPED_STREAM_REQUIRED")
    routes = _inventory(db, draft, lock)
    gm = _row(db, Mapping, Mapping.stream_id, stream.id, lock)
    ge = _row(db, Enrichment, Enrichment.stream_id, stream.id, lock)
    _check_revision(gm, draft.revision.mapping)
    _check_revision(ge, draft.revision.enrichment)
    # Preserve record extraction from existing product mapping or saved
    # stream config. No record-selection change in this authoring profile.
    cfg = stream.config_json or {}
    array = gm.event_array_path if gm is not None else cfg.get("event_array_path")
    root = gm.event_root_path if gm is not None else cfg.get("event_root_path")
    global_mapping = global_enrichment = None
    if draft.global_mapping is not None or draft.global_unmapped_fields_policy is not None:
        fields = _compose_mapping(draft.global_mapping,draft.global_unmapped_fields_policy,
                                  gm.field_mappings_json if gm is not None else {})
        _assert_mapping_paths_relative_to_extracted_event(fields, array, root)
        if gm is None or fields != gm.field_mappings_json:
            global_mapping = MappingUISaveMappingPayload(
                field_mappings=fields, event_array_path=array, event_root_path=root,
                raw_payload_mode=gm.raw_payload_mode if gm is not None else None)
    if draft.global_enrichment is not None:
        _validate_enrichment_row(ge)
        requested = _enrichment_payload(draft.global_enrichment)
        if (ge is None or requested.enrichment != ge.enrichment_json
                or requested.override_policy != ge.override_policy):
            global_enrichment = requested
    prepared = []
    for choice in sorted(draft.routes, key=lambda r: r.route_id):
        route = routes[choice.route_id]
        if (as_utc(route.updated_at) != as_utc(choice.route_updated_at)
                or route.enabled or route.status != "DISABLED"):
            raise TopologyRejected("DISABLED_CURRENT_ROUTE_REQUIRED")
        rm = _row(db, RouteMapping, RouteMapping.route_id, route.id, lock)
        re = _row(db, RouteEnrichment, RouteEnrichment.route_id, route.id, lock)
        _check_revision(rm, choice.revision.mapping)
        _check_revision(re, choice.revision.enrichment)
        mp = ep = None
        if choice.mapping is not None:
            # A simple replacement cannot silently discard advanced rules.
            if rm is not None:
                _basic_mapping(rm.field_mappings_json)
            if gm is not None:
                _basic_mapping(gm.field_mappings_json)
            if choice.mapping.mode == "inherit":
                if rm is not None:
                    mp = RouteMappingUISaveRequest(inherit=True)
            else:
                fields = _compose_mapping(choice.mapping.fields,choice.mapping.unmapped_fields_policy,
                    rm.field_mappings_json if rm is not None else
                    (global_mapping.field_mappings if global_mapping is not None else
                    gm.field_mappings_json if gm is not None else {}))
                _assert_mapping_paths_relative_to_extracted_event(fields, array, root)
                if rm is None or fields != rm.field_mappings_json:
                    mp = RouteMappingUISaveRequest(inherit=False, mapping=RouteMappingUISaveMappingPayload(
                        field_mappings=fields, event_array_path=array, event_root_path=root,
                        raw_payload_mode=rm.raw_payload_mode if rm is not None else
                        (gm.raw_payload_mode if gm is not None else None)))
        if choice.enrichment is not None:
            _validate_enrichment_row(re)
            _validate_enrichment_row(ge)
            if choice.enrichment.mode == "inherit":
                if re is not None:
                    ep = RouteEnrichmentUISaveRequest(inherit=True)
            else:
                requested = _enrichment_payload(choice.enrichment.config)
                if (re is None or requested.enrichment != re.enrichment_json
                        or requested.override_policy != re.override_policy):
                    ep = RouteEnrichmentUISaveRequest(inherit=False, enrichment=requested)
        prepared.append(PreparedRouteTransform(route.id, mp, ep))
    if global_mapping is None and global_enrichment is None and not any(
            r.mapping is not None or r.enrichment is not None for r in prepared):
        raise TopologyRejected("NO_CONFIGURATION_CHANGE")
    return PreparedTransform(stream.id, MappingUISaveRequest(mapping=global_mapping,
        enrichment=global_enrichment), tuple(prepared))


def prepare_transform(db, draft):
    """Read-only planning. Not an executable or authorization token."""
    try:
        draft = _check_draft(draft)
        with db.no_autoflush:
            return _prepare(db, draft, lock=False)
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("TRANSFORM_PLAN_REJECTED") from None


def _review_impacts(plan):
    changes = []
    for name in ("mapping", "enrichment"):
        if getattr(plan.global_payload, name) is not None:
            changes.append(ConfigurationImpact("STREAM", plan.stream_id, "REPLACE_" + name.upper()))
    for route in plan.routes:
        for name in ("mapping", "enrichment"):
            payload = getattr(route, name)
            if payload is not None:
                changes.append(ConfigurationImpact("ROUTE", route.route_id,
                    ("INHERIT_" if payload.inherit else "REPLACE_") + name.upper()))
    return tuple(changes)


def review_transform(factory: sessionmaker, draft: TransformDraft, *, request: Request):
    draft = _check_draft(draft)
    def review(db):
        plan = prepare_transform(db, draft)
        return build_review(factory, "transform.configure", draft, plan, _review_impacts(plan), request)
    return read_only_review(factory, review)


def apply_reviewed_transform(factory: sessionmaker, draft: TransformDraft, *,
                             request: Request, review: ConfigurationReview):
    if type(review) is not ConfigurationReview:
        raise TopologyRejected("REVIEW_REQUIRED")
    return persist_transform(factory, draft, request=request, review=review)


def persist_transform(factory: sessionmaker, draft: TransformDraft, *, request: Request,
                      review: ConfigurationReview | None = None) -> TransformReceipt:
    """Commit one exact typed draft via shared product stages.

    Trusted caller must establish mutation authority and exact approval.
    No public tool, distributed runtime exclusion or retry contract.
    """
    if not isinstance(factory, sessionmaker) or not isinstance(request, Request):
        raise TopologyRejected()
    try:
        draft = _check_draft(draft)
        with factory.begin() as db:
            if db.get_bind().dialect.name != "postgresql":
                raise TopologyRejected("POSTGRESQL_TRANSACTION_REQUIRED")
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            _lock_rows(db, Connector.__table__, [draft.reference.connector_id])
            _lock_rows(db, Source.__table__, [draft.reference.source_id])
            _lock_rows(db, Stream.__table__, [draft.stream_id])
            plan = _prepare(db, draft, lock=True)
            if is_stream_runtime_active(enabled=False, status="STOPPED", stream_id=plan.stream_id):
                raise TopologyRejected("STREAM_RUNTIME_OWNER_ACTIVE")
            fingerprint = None
            if review is not None:
                fingerprint = verify_review(factory, review, "transform.configure", draft, plan,
                                            _review_impacts(plan), request)
            if plan.global_payload.mapping is not None or plan.global_payload.enrichment is not None:
                stage_runtime_mapping_ui_config(db, plan.stream_id, plan.global_payload, request=request)
            for r in plan.routes:
                if r.mapping is not None:
                    stage_route_mapping_ui_config(db, r.route_id, r.mapping)
                if r.enrichment is not None:
                    stage_route_enrichment_ui_config(db, r.route_id, r.enrichment)
            db.flush()
            gm = _row(db, Mapping, Mapping.stream_id, plan.stream_id)
            ge = _row(db, Enrichment, Enrichment.stream_id, plan.stream_id)
            effective = []
            for r in plan.routes:
                rm = _row(db, RouteMapping, RouteMapping.route_id, r.route_id)
                re = _row(db, RouteEnrichment, RouteEnrichment.route_id, r.route_id)
                result = build_route_transform_effective(route_id=r.route_id, stream_id=plan.stream_id,
                    route_mapping=rm, route_enrichment=re, stream_mapping=gm, stream_enrichment=ge)
                effective.append(EffectiveTransformReceipt(r.route_id, result.mapping_source,
                    result.enrichment_source, result.processing_status,
                    len([k for k in result.effective_field_mappings if k not in FIELD_MAPPINGS_META_KEYS]),
                    result.enrichment_count, _transform_revision(rm, re),
                    get_unmapped_fields_policy(result.effective_field_mappings)))
            journal.record_audit_event(db, action="STREAM_EDITED", entity_type="STREAM",
                entity_id=plan.stream_id, details={"source":"native_mcp_transform",
                    "global_mapping":plan.global_payload.mapping is not None,
                    "global_enrichment":plan.global_payload.enrichment is not None,
                    "route_ids":[r.route_id for r in plan.routes if r.mapping is not None or r.enrichment is not None]},
                request=request)
            receipt = TransformReceipt(plan.stream_id, _transform_revision(gm, ge), tuple(effective),
                                       review_fingerprint=fingerprint)
        return receipt
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("TRANSFORM_PERSISTENCE_UNCONFIRMED") from None
