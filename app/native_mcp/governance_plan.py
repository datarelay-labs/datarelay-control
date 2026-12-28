"""Internal create-only governance authoring over existing product workflows.

No public grant, rule deletion, finding resolution or activation. Explicit
inherited bundle replacement acknowledgement is not mutation authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal

from fastapi import Request
from pydantic import AwareDatetime, Field, field_validator, model_validator
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from app.audit.service import audit_actor_from_request
from app.classification.models import StreamClassificationRule
from app.classification.operator_workflow import create_classification_rule
from app.classification.schemas import ClassificationLevel, ClassificationRuleCreateRequest
from app.config_concurrency import as_utc
from app.connectors.models import Connector
from app.connectors.source_reference import PositiveId, SavedHttpConnectorReference, require_current_http_reference
from app.enrichments.models import Enrichment
from app.mappings.models import Mapping
from app.native_mcp.configuration_review import (
    ConfigurationReview, ConfigurationImpact, build_review, read_only_review, verify_review,
)
from app.native_mcp.topology_plan import DraftModel, MAX_DESTINATIONS, TopologyRejected, _label
from app.native_mcp.topology_transaction import _lock_rows
from app.native_mcp.transform_plan import MemberPath, RowRevision, TransformRevision, _row, _check_revision
from app.platform_admin import journal
from app.protection.models import StreamPolicyRule, StreamProtectionRule
from app.protection.operator_workflow import upsert_protection_rule_direct
from app.protection.policy_operator_workflow import create_policy_rule
from app.protection.policy_schemas import PolicyActionType, PolicyRuleCreateRequest
from app.protection.schemas import ProtectionMode, ProtectionRuleDirectEntry, SensitivityClass
from app.route_classification.models import RouteClassificationRule
from app.route_classification.operator_workflow import create_route_classification_rule
from app.route_policy.models import RoutePolicyRule
from app.route_policy.operator_workflow import create_route_policy_rule
from app.route_protection.models import RouteProtectionRule
from app.route_protection.operator_workflow import create_route_protection_rule
from app.route_transform.models import RouteMapping, RouteEnrichment
from app.routes.models import Route
from app.runtime.route_classification_service import get_route_classification_effective
from app.runtime.route_policy_service import get_route_policy_effective
from app.runtime.route_protection_service import get_route_protection_effective
from app.sources.models import Source
from app.streams.models import Stream
from app.streams.runtime_eligibility import is_stream_runtime_active

MAX_RULES = 64
Family = Literal["protection", "classification", "policy"]
RuleName = Annotated[str, Field(min_length=1, max_length=128)]
Revisions = Annotated[tuple[RowRevision, ...], Field(max_length=MAX_RULES)]


class RuleInventory(DraftModel):
    protection: Revisions
    classification: Revisions
    policy: Revisions


class ProtectionChoice(DraftModel):
    field_path: MemberPath
    sensitivity_class: SensitivityClass
    protection_mode: ProtectionMode


class ClassificationChoice(DraftModel):
    name: RuleName
    sensitivity_class: SensitivityClass
    classification_level: ClassificationLevel

    _name = field_validator("name")(_label)


class PolicyChoice(DraftModel):
    name: RuleName
    sensitivity_class: SensitivityClass | None = None
    classification_level: ClassificationLevel | None = None
    action_type: PolicyActionType

    _name = field_validator("name")(_label)

    @model_validator(mode="after")
    def condition_required(self):
        if self.sensitivity_class is None and self.classification_level is None:
            raise ValueError("policy condition required")
        return self


class RuleCreates(DraftModel):
    protection: Annotated[tuple[ProtectionChoice, ...], Field(max_length=MAX_RULES)] = ()
    classification: Annotated[tuple[ClassificationChoice, ...], Field(max_length=MAX_RULES)] = ()
    policy: Annotated[tuple[PolicyChoice, ...], Field(max_length=MAX_RULES)] = ()

    @model_validator(mode="after")
    def unique(self):
        for entries, key in ((self.protection, "field_path"), (self.classification, "name"),
                             (self.policy, "name")):
            if len({getattr(r, key).casefold() for r in entries}) != len(entries):
                raise ValueError("duplicate requested rule")
        return self


class RouteGovernance(DraftModel):
    route_id: PositiveId
    route_updated_at: AwareDatetime
    transform: TransformRevision
    inventory: RuleInventory
    create: RuleCreates = Field(default_factory=RuleCreates)
    acknowledge_inherited_replacement: Annotated[tuple[Family, ...], Field(max_length=3)] = ()


class GovernanceDraft(DraftModel):
    reference: SavedHttpConnectorReference
    stream_id: PositiveId
    stream_updated_at: AwareDatetime
    transform: TransformRevision
    inventory: RuleInventory
    create: RuleCreates = Field(default_factory=RuleCreates)
    routes: Annotated[tuple[RouteGovernance, ...], Field(max_length=MAX_DESTINATIONS)]

    @model_validator(mode="after")
    def shape(self):
        if len({r.route_id for r in self.routes}) != len(self.routes):
            raise ValueError("duplicate route")
        total = sum(len(getattr(bundle, f)) for bundle in
                    (self.create, *(r.create for r in self.routes)) for f in FAMILIES)
        if not 1 <= total <= MAX_RULES:
            raise ValueError("bounded explicit rule creation required")
        return self


FAMILIES = ("protection", "classification", "policy")
GLOBAL_MODELS = (StreamProtectionRule, StreamClassificationRule, StreamPolicyRule)
ROUTE_MODELS = (RouteProtectionRule, RouteClassificationRule, RoutePolicyRule)


@dataclass(frozen=True)
class RuleCreation:
    scope: str
    scope_id: int
    family: str
    rule_id: int
    revision: RowRevision


@dataclass(frozen=True)
class GovernanceEffect:
    route_id: int
    protection_status: str
    classification_status: str
    policy_status: str
    protection_count: int
    classification_count: int
    policy_count: int


@dataclass(frozen=True)
class GovernancePlan:
    stream_id: int
    created_rule_count: int
    inherited_replacements: tuple[tuple[int, str], ...]


@dataclass(frozen=True)
class GovernanceReceipt:
    stream_id: int
    created: tuple[RuleCreation, ...]
    effective: tuple[GovernanceEffect, ...]
    persisted: bool = True
    activated: bool = False
    review_fingerprint: str | None = None


def _validated(draft):
    if type(draft) is not GovernanceDraft:
        raise TopologyRejected()
    return GovernanceDraft.model_validate(draft.model_dump())


def _inventory(db, models, key, scope_id, refs, lock):
    result = {}
    for family, model in zip(FAMILIES, models):
        stmt = select(model).where(getattr(model, key) == scope_id).order_by(model.id).limit(MAX_RULES+1)
        if lock:
            stmt = stmt.with_for_update()
        rows = db.execute(stmt.execution_options(populate_existing=True)).scalars().all()
        expected = sorted(getattr(refs, family), key=lambda r: r.row_id)
        if len(rows) != len(expected):
            raise TopologyRejected("GOVERNANCE_REVISION_STALE")
        for row, ref in zip(rows, expected):
            _check_revision(row, ref)
        result[family] = rows
    return result


def _check_transform(db, mapping_model, enrichment_model, key, scope_id, ref, lock):
    _check_revision(_row(db, mapping_model, getattr(mapping_model, key), scope_id, lock), ref.mapping)
    _check_revision(_row(db, enrichment_model, getattr(enrichment_model, key), scope_id, lock), ref.enrichment)


def _prepare(db, draft, lock):
    require_current_http_reference(db, draft.reference)
    stream = _row(db, Stream, Stream.id, draft.stream_id, lock)
    if (stream is None or as_utc(stream.updated_at) != as_utc(draft.stream_updated_at)
            or stream.source_id != draft.reference.source_id or stream.connector_id != draft.reference.connector_id
            or stream.stream_type != draft.reference.source_type):
        raise TopologyRejected()
    if stream.enabled or stream.status != "STOPPED":
        raise TopologyRejected("STOPPED_STREAM_REQUIRED")
    stmt = select(Route).where(Route.stream_id == stream.id).order_by(Route.id).limit(MAX_DESTINATIONS+1)
    if lock:
        stmt = stmt.with_for_update()
    routes = db.execute(stmt.execution_options(populate_existing=True)).scalars().all()
    if [r.id for r in routes] != sorted(r.route_id for r in draft.routes):
        raise TopologyRejected("ROUTE_INVENTORY_CHANGED")
    _check_transform(db, Mapping, Enrichment, "stream_id", stream.id, draft.transform, lock)
    global_rows = _inventory(db, GLOBAL_MODELS, "stream_id", stream.id, draft.inventory, lock)
    count = 0
    for family in FAMILIES:
        desired = getattr(draft.create, family)
        if desired and global_rows[family]:
            raise TopologyRejected("EXISTING_RULE_BUNDLE_REVIEW_REQUIRED")
        count += len(desired)
    choices = {r.route_id:r for r in draft.routes}
    replacements = []
    for row in routes:
        choice = choices[row.id]
        if as_utc(row.updated_at) != as_utc(choice.route_updated_at) or row.enabled or row.status != "DISABLED":
            raise TopologyRejected("DISABLED_CURRENT_ROUTE_REQUIRED")
        _check_transform(db, RouteMapping, RouteEnrichment, "route_id", row.id, choice.transform, lock)
        route_rows = _inventory(db, ROUTE_MODELS, "route_id", row.id, choice.inventory, lock)
        expected = set()
        for family in FAMILIES:
            desired = getattr(choice.create, family)
            if desired:
                if route_rows[family]:
                    raise TopologyRejected("EXISTING_RULE_BUNDLE_REVIEW_REQUIRED")
                if getattr(draft.create, family) or any(r.enabled for r in global_rows[family]):
                    expected.add(family)
                count += len(desired)
        if (set(choice.acknowledge_inherited_replacement) != expected
                or len(choice.acknowledge_inherited_replacement) != len(expected)):
            raise TopologyRejected("INHERITED_REPLACEMENT_REVIEW_REQUIRED")
        replacements.extend((row.id, f) for f in sorted(expected))
    return GovernancePlan(stream.id, count, tuple(replacements))


def prepare_governance(db, draft):
    """Read-only plan; no mutation or approval token."""
    try:
        draft = _validated(draft)
        with db.no_autoflush:
            return _prepare(db, draft, False)
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("GOVERNANCE_PLAN_REJECTED") from None


def _create_bundle(db, bundle, scope, scope_id, actor):
    created = []
    for item in bundle.protection:
        p = ProtectionRuleDirectEntry(**item.model_dump(), enabled=True)
        if scope == "stream":
            row, outcome = upsert_protection_rule_direct(db, stream_id=scope_id,
                actor_username=actor, **p.model_dump())
            if outcome != "created" or row is None:
                raise TopologyRejected("GOVERNANCE_REVISION_STALE")
        else:
            row = create_route_protection_rule(db, route_id=scope_id,
                actor_username=actor, **p.model_dump())
        created.append(("protection",row))
    for item in bundle.classification:
        p = ClassificationRuleCreateRequest(name=item.name, enabled=True,
            condition_json={"sensitivity_class":item.sensitivity_class},
            classification_level=item.classification_level)
        kwargs = p.model_dump()
        row = (create_classification_rule(db,stream_id=scope_id,**kwargs) if scope=="stream"
               else create_route_classification_rule(db,route_id=scope_id,**kwargs))
        created.append(("classification",row))
    for item in bundle.policy:
        p = PolicyRuleCreateRequest(name=item.name, enabled=True, action_type=item.action_type,
            condition_json={"sensitivity_class":item.sensitivity_class,
                            "classification_level":item.classification_level})
        kwargs = p.model_dump(exclude_none=True)
        row = (create_policy_rule(db,stream_id=scope_id,**kwargs) if scope=="stream"
               else create_route_policy_rule(db,route_id=scope_id,**kwargs))
        created.append(("policy",row))
    return [RuleCreation(scope, scope_id, family, row.id,
                         RowRevision(row_id=row.id,updated_at=as_utc(row.updated_at)))
            for family,row in created]


def _review_impacts(draft, plan):
    result = []
    for scope, scope_id, bundle in (("STREAM", draft.stream_id, draft.create),
                                     *(("ROUTE", r.route_id, r.create) for r in draft.routes)):
        for family in FAMILIES:
            entries = getattr(bundle, family)
            if entries:
                result.append(ConfigurationImpact(scope, scope_id, "CREATE_" + family.upper(),
                    tuple(r.field_path if family == "protection" else r.name for r in entries)))
    result.extend(ConfigurationImpact("ROUTE", route_id, "REPLACE_INHERITED_" + family.upper())
                  for route_id, family in plan.inherited_replacements)
    return tuple(result)


def review_governance(factory: sessionmaker, draft: GovernanceDraft, *, request: Request):
    draft = _validated(draft)
    def review(db):
        plan = prepare_governance(db, draft)
        return build_review(factory, "governance.create", draft, plan, _review_impacts(draft, plan), request)
    return read_only_review(factory, review)


def apply_reviewed_governance(factory: sessionmaker, draft: GovernanceDraft, *,
                              request: Request, review: ConfigurationReview):
    if type(review) is not ConfigurationReview:
        raise TopologyRejected("REVIEW_REQUIRED")
    return persist_governance(factory, draft, request=request, review=review)


def persist_governance(factory: sessionmaker, draft: GovernanceDraft, *, request: Request,
                       review: ConfigurationReview | None = None):
    """Trusted caller with established exact-draft mutation approval only."""
    if not isinstance(factory, sessionmaker) or not isinstance(request, Request):
        raise TopologyRejected()
    try:
        draft = _validated(draft)
        with factory.begin() as db:
            if db.get_bind().dialect.name != "postgresql":
                raise TopologyRejected("POSTGRESQL_TRANSACTION_REQUIRED")
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            _lock_rows(db, Connector.__table__, [draft.reference.connector_id])
            _lock_rows(db, Source.__table__, [draft.reference.source_id])
            _lock_rows(db, Stream.__table__, [draft.stream_id])
            plan = _prepare(db, draft, True)
            if is_stream_runtime_active(enabled=False, status="STOPPED", stream_id=draft.stream_id):
                raise TopologyRejected("STREAM_RUNTIME_OWNER_ACTIVE")
            fingerprint = None
            if review is not None:
                fingerprint = verify_review(factory, review, "governance.create", draft, plan,
                                            _review_impacts(draft, plan), request)
            actor = audit_actor_from_request(request).actor_username or "system"
            created = _create_bundle(db,draft.create,"stream",draft.stream_id,actor)
            for route in sorted(draft.routes,key=lambda r:r.route_id):
                created.extend(_create_bundle(db,route.create,"route",route.route_id,actor))
            if len(created) != plan.created_rule_count:
                raise TopologyRejected()
            db.flush()
            effects = []
            for route in sorted(draft.routes,key=lambda r:r.route_id):
                p = get_route_protection_effective(db,route.route_id)
                c = get_route_classification_effective(db,route.route_id)
                y = get_route_policy_effective(db,route.route_id)
                effects.append(GovernanceEffect(route.route_id,p.processing_status,c.processing_status,
                    y.processing_status,p.rule_count,c.rule_count,y.rule_count))
            journal.record_audit_event(db,action="STREAM_EDITED",entity_type="STREAM",
                entity_id=draft.stream_id,request=request,details={"source":"native_mcp_governance",
                "created_rules":[{"scope":r.scope,"scope_id":r.scope_id,
                                   "family":r.family,"rule_id":r.rule_id} for r in created],
                "inherited_replacements":list(plan.inherited_replacements)})
            receipt = GovernanceReceipt(draft.stream_id,tuple(created),tuple(effects), review_fingerprint=fingerprint)
        return receipt
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("GOVERNANCE_PERSISTENCE_UNCONFIRMED") from None
