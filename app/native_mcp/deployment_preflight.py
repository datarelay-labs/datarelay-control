"""Read-only configuration preflight for an explicitly selected deployment.

No activation, connectivity probe, authorization, test send or execution.
Saved configuration and actual delivery evidence are distinct.
"""
from dataclasses import dataclass
from typing import Annotated

from pydantic import AwareDatetime, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.config_concurrency import as_utc
from app.connectors.source_reference import (
    PositiveId, SavedHttpConnectorReference, read_saved_http_reference, require_current_http_reference, valid_discovery_path,
)
from app.destinations.config_validation import validate_destination_config
from app.destinations.models import Destination
from app.dynamic_routing.models import StreamDynamicRoute
from app.enrichments.models import Enrichment
from app.failover_routing.models import StreamFailoverRoute
from app.mappings.models import Mapping
from app.mappers.unmapped_policy import UNMAPPED_FIELDS_POLICY_KEY, get_unmapped_fields_policy
from app.native_mcp.configuration_review import read_only_review
from app.native_mcp.governance_plan import (
    RuleInventory, GLOBAL_MODELS, ROUTE_MODELS, FAMILIES, MAX_RULES, _inventory as check_rule_inventory, _check_transform,
)
from app.native_mcp.topology_plan import DraftModel, MAX_DESTINATIONS, TopologyRejected
from app.native_mcp.transform_plan import RowRevision, TransformRevision
from app.route_transform.models import RouteMapping, RouteEnrichment
from app.routes.models import Route
from app.runtime.route_classification_service import get_route_classification_effective
from app.runtime.route_policy_service import get_route_policy_effective
from app.runtime.route_protection_service import get_route_protection_effective
from app.runtime.route_transform_service import get_route_transform_effective
from app.sources.models import Source
from app.streams.models import Stream
from app.streams.runtime_eligibility import is_stream_runtime_active
from app.runners.stream_runner import StreamRunner
from app.scheduler import runtime_state as scheduler_runtime_state


class DeployRouteReference(DraftModel):
    route_id: PositiveId
    route_updated_at: AwareDatetime
    destination_id: PositiveId
    destination_updated_at: AwareDatetime
    transform: TransformRevision
    rules: RuleInventory
    selected: bool


class DeploymentReference(DraftModel):
    reference: SavedHttpConnectorReference
    stream_id: PositiveId
    stream_updated_at: AwareDatetime
    transform: TransformRevision
    rules: RuleInventory
    routes: Annotated[tuple[DeployRouteReference, ...], Field(min_length=1,max_length=MAX_DESTINATIONS)]

    @model_validator(mode="after")
    def selection(self):
        if len({r.route_id for r in self.routes}) != len(self.routes):
            raise ValueError("duplicate route")
        if not any(r.selected for r in self.routes):
            raise ValueError("explicit route selection required")
        return self


@dataclass(frozen=True)
class RoutePreflight:
    route_id: int
    destination_id: int
    selected: bool
    destination_enabled: bool
    transform_status: str
    protection_status: str
    classification_status: str
    policy_status: str
    mapping_count: int
    blockers: tuple[str, ...]
    unmapped_fields_policy: str = "pass_through"
    explicit_raw_mapping: bool = False


@dataclass(frozen=True)
class DeploymentPreflight:
    stream_id: int
    routes: tuple[RoutePreflight, ...]
    configuration_blockers: tuple[str, ...]
    unverified_evidence: tuple[str, ...]
    # Deliberately not an executable deployment receipt.
    deployment_ready: bool = False
    activated: bool = False
    delivery_performed: bool = False
    persisted: bool = False

    @property
    def configuration_checks_passed(self):
        return not self.configuration_blockers and not any(
            r.blockers for r in self.routes if r.selected)


def _current(row, revision):
    return row is not None and row.updated_at is not None and as_utc(row.updated_at)==as_utc(revision)


def _preflight(db, ref, *, run_once=False):
    require_current_http_reference(db, ref.reference)
    stream = db.get(Stream, ref.stream_id)
    if (not _current(stream, ref.stream_updated_at)
            or stream.source_id != ref.reference.source_id
            or stream.connector_id != ref.reference.connector_id
            or stream.stream_type != ref.reference.source_type):
        raise TopologyRejected("DEPLOYMENT_REFERENCE_STALE")
    routes = db.execute(select(Route).where(Route.stream_id==stream.id)
        .order_by(Route.id).limit(MAX_DESTINATIONS+1)).scalars().all()
    if [r.id for r in routes] != sorted(r.route_id for r in ref.routes):
        raise TopologyRejected("ROUTE_INVENTORY_CHANGED")
    _check_transform(db, Mapping, Enrichment, "stream_id", stream.id, ref.transform, False)
    check_rule_inventory(db, GLOBAL_MODELS, "stream_id", stream.id, ref.rules, False)

    blockers = []
    if stream.enabled or stream.status != "STOPPED":
        blockers.append("STOPPED_STREAM_REQUIRED")
    elif run_once and StreamRunner.is_loading_admitted_context(stream.id):
        # Ignore only the enclosing loader's own run locks, never a worker.
        if (StreamRunner.is_worker_ownership_held(stream.id)
                or scheduler_runtime_state.is_stream_worker_alive(stream.id)):
            blockers.append("STREAM_RUNTIME_OWNER_ACTIVE")
    elif is_stream_runtime_active(enabled=False,status="STOPPED",stream_id=stream.id):
        blockers.append("STREAM_RUNTIME_OWNER_ACTIVE")
    source = db.execute(select(Source.enabled).where(Source.id==stream.source_id)).scalar_one()
    if not source:
        blockers.append("SOURCE_DISABLED")
    config = stream.config_json or {}
    if not isinstance(config, dict) or not valid_discovery_path(config.get("endpoint")) or config.get("method") != "GET":
        blockers.append("SUPPORTED_HTTP_REQUEST_REQUIRED")
    if type(stream.polling_interval) is not int or not 1 <= stream.polling_interval <= 86400:
        blockers.append("POLLING_INTERVAL_INVALID")
    if ref.transform.mapping is None:
        blockers.append("SAVED_MAPPING_REQUIRED")
    if (db.execute(select(StreamDynamicRoute.id).where(StreamDynamicRoute.stream_id==stream.id).limit(1)).first()
            or db.execute(select(StreamFailoverRoute.id).where(StreamFailoverRoute.stream_id==stream.id).limit(1)).first()):
        blockers.append("DYNAMIC_OR_FAILOVER_REVIEW_REQUIRED")

    choices = {r.route_id:r for r in ref.routes}
    results = []
    for route in routes:
        choice = choices[route.id]
        dest = db.get(Destination,choice.destination_id)
        if (not _current(route,choice.route_updated_at)
                or not _current(dest,choice.destination_updated_at) or route.destination_id != dest.id):
            raise TopologyRejected("DEPLOYMENT_REFERENCE_STALE")
        _check_transform(db, RouteMapping, RouteEnrichment, "route_id", route.id, choice.transform, False)
        check_rule_inventory(db, ROUTE_MODELS, "route_id", route.id, choice.rules, False)
        # Initial profile accepts a disabled topology only. Do not silently
        # add an already enabled sibling to the selected deployment.
        if run_once:
            # Product Run Now executes every enabled Route, not a subset.
            if bool(route.enabled) != choice.selected or route.status != (
                    "ENABLED" if choice.selected else "DISABLED"):
                blockers.append("RUN_NOW_ROUTE_SELECTION_MISMATCH")
        elif route.enabled or route.status != "DISABLED":
            blockers.append("DISABLED_ROUTE_INVENTORY_REQUIRED")
        route_blockers = []
        if choice.selected:
            if dest.destination_type not in {"SYSLOG_UDP","SYSLOG_TCP","SYSLOG_TLS","WEBHOOK_POST"}:
                route_blockers.append("UNSUPPORTED_DESTINATION")
            else:
                try:
                    validate_destination_config(dest.destination_type, dict(dest.config_json or {}))
                except ValueError:
                    route_blockers.append("DESTINATION_CONFIG_INVALID")
        t = get_route_transform_effective(db,route.id)
        p = get_route_protection_effective(db,route.id)
        c = get_route_classification_effective(db,route.id)
        y = get_route_policy_effective(db,route.id)
        # An accidental empty mapping is still insufficient. The existing
        # product's explicit zero-field pass-through is an intentional raw
        # mapping, not a claim that downstream governance leaves it raw.
        fields=t.effective_field_mappings
        raw_mapping=fields=={UNMAPPED_FIELDS_POLICY_KEY:"pass_through"}
        mapping_count=len(fields)-int(UNMAPPED_FIELDS_POLICY_KEY in fields)
        if choice.selected and mapping_count==0 and not raw_mapping:
            route_blockers.append("MAPPED_OUTPUT_REVIEW_REQUIRED")
        results.append(RoutePreflight(route.id,dest.id,choice.selected,bool(dest.enabled),
            t.processing_status,p.processing_status,c.processing_status,y.processing_status,
            mapping_count,tuple(route_blockers),get_unmapped_fields_policy(fields),raw_mapping))
    return DeploymentPreflight(stream.id,tuple(results),tuple(dict.fromkeys(blockers)),
        ("CURRENT_SOURCE_TEST_UNVERIFIED","RECORD_AND_SYNC_POSITION_UNVERIFIED",
         "EXACT_PIPELINE_EVIDENCE_UNVERIFIED","DESTINATION_RECEIPT_UNVERIFIED",
         "EXPLICIT_DEPLOY_APPROVAL_UNVERIFIED"))


def preflight_deployment(factory: sessionmaker, ref: DeploymentReference) -> DeploymentPreflight:
    if type(ref) is not DeploymentReference:
        raise TopologyRejected()
    try:
        ref = DeploymentReference.model_validate(ref.model_dump())
        return read_only_review(factory,lambda db: _preflight(db,ref))
    except TopologyRejected:
        raise
    except Exception:
        raise TopologyRejected("DEPLOYMENT_PREFLIGHT_REJECTED") from None


class DeploymentSelection(DraftModel):
    stream_id: PositiveId
    selected_route_ids: Annotated[tuple[PositiveId, ...], Field(min_length=1, max_length=MAX_DESTINATIONS)]

    @model_validator(mode="after")
    def unique_routes(self):
        if len(set(self.selected_route_ids)) != len(self.selected_route_ids):
            raise ValueError("duplicate route selection")
        return self


def _read_transform_revision(db, mapping_model, enrichment_model, key, scope_id):
    def read(model):
        row = db.execute(select(model.id, model.updated_at)
            .where(getattr(model, key) == scope_id)).one_or_none()
        return None if row is None else RowRevision(row_id=row.id, updated_at=as_utc(row.updated_at))
    return TransformRevision(mapping=read(mapping_model), enrichment=read(enrichment_model))


def _read_rule_revisions(db, models, key, scope_id):
    values = {}
    for family, model in zip(FAMILIES, models):
        rows = db.execute(select(model.id, model.updated_at)
            .where(getattr(model, key) == scope_id).order_by(model.id).limit(MAX_RULES+1)).all()
        if len(rows) > MAX_RULES:
            raise TopologyRejected("GOVERNANCE_INVENTORY_LIMIT")
        values[family] = tuple(RowRevision(row_id=r.id, updated_at=as_utc(r.updated_at)) for r in rows)
    return RuleInventory(**values)


def read_deployment_reference(db, selection: DeploymentSelection):
    """Capture exact saved metadata in one caller-owned read-only snapshot."""
    if type(selection) is not DeploymentSelection:
        raise TopologyRejected("DEPLOYMENT_SELECTION_REQUIRED")
    selection = DeploymentSelection.model_validate(selection.model_dump())
    stream = db.execute(select(Stream.id, Stream.connector_id, Stream.source_id, Stream.updated_at)
        .where(Stream.id == selection.stream_id)).one_or_none()
    if stream is None:
        raise TopologyRejected("DEPLOYMENT_REFERENCE_STALE")
    reference = read_saved_http_reference(db, stream.connector_id)
    if reference.source_id != stream.source_id:
        raise TopologyRejected("DEPLOYMENT_REFERENCE_STALE")
    rows = db.execute(select(Route.id, Route.updated_at, Route.destination_id,
                             Destination.updated_at.label("destination_updated_at"))
        .outerjoin(Destination, Destination.id == Route.destination_id)
        .where(Route.stream_id == stream.id).order_by(Route.id).limit(MAX_DESTINATIONS+1)).all()
    if (len(rows) > MAX_DESTINATIONS or not set(selection.selected_route_ids) <= {r.id for r in rows}
            or any(r.destination_updated_at is None for r in rows)):
        raise TopologyRejected("ROUTE_INVENTORY_CHANGED")
    routes = tuple(DeployRouteReference(route_id=r.id, route_updated_at=as_utc(r.updated_at),
        destination_id=r.destination_id, destination_updated_at=as_utc(r.destination_updated_at),
        selected=r.id in selection.selected_route_ids,
        transform=_read_transform_revision(db, RouteMapping, RouteEnrichment, "route_id", r.id),
        rules=_read_rule_revisions(db, ROUTE_MODELS, "route_id", r.id)) for r in rows)
    result = DeploymentReference(reference=reference, stream_id=stream.id,
        stream_updated_at=as_utc(stream.updated_at),
        transform=_read_transform_revision(db, Mapping, Enrichment, "stream_id", stream.id),
        rules=_read_rule_revisions(db, GLOBAL_MODELS, "stream_id", stream.id), routes=routes)
    # The client must be able to submit the complete reference through the
    # existing 16 KiB MCP request limit. Do not silently truncate rule IDs.
    if len(result.model_dump_json().encode("utf-8")) > 12 * 1024:
        raise TopologyRejected("DEPLOYMENT_REFERENCE_TOO_LARGE")
    return result
