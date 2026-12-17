"""Typed configuration tool registration; no authority or default write provider.

Not installed on the read-grant resource server. A trusted host must authorize
each operation, establish sample ownership and exact-draft approval, and use
the existing product services. The registration itself grants no permission.
"""
import json
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from app.connectors.source_reference import PositiveId, SavedHttpConnectorReference
from app.native_mcp.connector_plan import HttpConnectorDraft
from app.native_mcp.connector_reference import HttpDiscoveryDraft
from app.native_mcp.discovery_analysis import DiscoveryCandidates
from app.native_mcp.topology_plan import TopologyDraft
from app.native_mcp.topology_transaction import TopologyReceipt
from app.native_mcp.transform_plan import TransformDraft, TransformReceipt
from app.native_mcp.governance_plan import GovernanceDraft, GovernanceReceipt
from app.native_mcp.pipeline_preview import SavedRoutePreviewReference
from app.native_mcp.test_delivery import TestDeliveryDraft, TestDeliveryReceipt
from app.runtime.schemas import RuntimeStreamRunOnceResponse


def register_configuration_tools(server, *, create_connector, discover, apply_topology):
    """Explicit trusted callbacks only; never call from the read catalog."""
    if not all(callable(fn) for fn in (create_connector, discover, apply_topology)):
        raise ValueError("explicit authorized configuration providers required")
    write = ToolAnnotations(read_only_hint=False, destructive_hint=False,
                            idempotent_hint=False, open_world_hint=False)
    network = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                              idempotent_hint=False, open_world_hint=True)

    @server.tool(annotations=write)
    async def create_http_connector(draft: HttpConnectorDraft) -> SavedHttpConnectorReference:
        """Create a stopped declarative HTTP Connector using the approved product service."""
        try:
            return await create_connector(draft)
        except Exception:
            raise ToolError("Connector creation rejected or unconfirmed.") from None

    @server.tool(annotations=network)
    async def discover_http_source(draft: HttpDiscoveryDraft) -> DiscoveryCandidates:
        """Read bounded record-path candidates from an authorized saved Source."""
        try:
            return await discover(draft)
        except Exception:
            raise ToolError("Source discovery unavailable or not authorized.") from None

    @server.tool(annotations=write)
    async def apply_disabled_topology(draft: Annotated[TopologyDraft, BeforeValidator(_wire_model(TopologyDraft))]) -> TopologyReceipt:
        """Save explicitly approved Stream and Routes without activating delivery."""
        try:
            return await apply_topology(draft)
        except Exception:
            raise ToolError("Topology apply rejected or unconfirmed.") from None


# MCP SDK validates Python dictionaries from JSON-RPC. Decode the typed
# contract in JSON mode (arrays and ISO dates) without relaxing scalar types.
def _wire_model(model):
    def validate(value):
        if type(value) is model:
            return value
        if type(value) is not dict:
            raise ValueError("configuration object required")
        return model.model_validate_json(json.dumps(value, allow_nan=False))
    return validate


class RoutePreviewSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    route_id: int
    preview_event_count: int
    preview_message_count: int
    delivery_allowed: bool | None
    delivery_performed: Literal[False] = False
    checkpoint_advanced: Literal[False] = False
    persisted: Literal[False] = False


def register_processing_tools(server, *, apply_transform, apply_governance, preview):
    """Connect existing approved processing services, never a read grant."""
    if not all(callable(fn) for fn in (apply_transform, apply_governance, preview)):
        raise ValueError("explicit authorized processing providers required")
    write = ToolAnnotations(read_only_hint=False, destructive_hint=False,
                            idempotent_hint=False, open_world_hint=False)
    read = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                           idempotent_hint=True, open_world_hint=False)

    @server.tool(annotations=write)
    async def configure_transform(draft: Annotated[TransformDraft, BeforeValidator(_wire_model(TransformDraft))]) -> TransformReceipt:
        """Save approved global and per-Route mapping/enrichment."""
        try:
            return await apply_transform(draft)
        except Exception:
            raise ToolError("Transform apply rejected or unconfirmed.") from None

    @server.tool(annotations=write)
    async def configure_governance(draft: Annotated[GovernanceDraft, BeforeValidator(_wire_model(GovernanceDraft))]) -> GovernanceReceipt:
        """Save approved protection, classification and policy rules."""
        try:
            return await apply_governance(draft)
        except Exception:
            raise ToolError("Governance apply rejected or unconfirmed.") from None

    @server.tool(annotations=read)
    async def preview_saved_processing(reference: Annotated[SavedRoutePreviewReference, BeforeValidator(_wire_model(SavedRoutePreviewReference))]) -> RoutePreviewSummary:
        """Preview a saved Route against an authorized sample, without delivery or checkpoint effects."""
        try:
            return await preview(reference)
        except Exception:
            raise ToolError("Saved processing preview rejected.") from None


class ManualRunDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    stream_id: PositiveId
    stream_updated_at: AwareDatetime


def register_execution_tools(server, *, test_delivery, run_once=None):
    """Explicit authorized callbacks only; no default activation or write grant."""
    if not callable(test_delivery) or (run_once is not None and not callable(run_once)):
        raise ValueError("explicit authorized execution providers required")
    effect = ToolAnnotations(read_only_hint=False, destructive_hint=False,
                             idempotent_hint=False, open_world_hint=True)

    @server.tool(annotations=effect)
    async def test_destination_delivery(draft: Annotated[TestDeliveryDraft, BeforeValidator(_wire_model(TestDeliveryDraft))]) -> TestDeliveryReceipt:
        """Send approved synthetic test events to one saved enabled Destination."""
        try:
            return await test_delivery(draft)
        except Exception:
            raise ToolError("Test delivery rejected or outcome unconfirmed.") from None

    if run_once is not None:
        @server.tool(annotations=effect)
        async def run_saved_stream_once(draft: Annotated[ManualRunDraft, BeforeValidator(_wire_model(ManualRunDraft))]) -> RuntimeStreamRunOnceResponse:
            """Execute one approved cycle through the existing Runtime. Does not enable scheduling."""
            try:
                return await run_once(draft)
            except Exception:
                raise ToolError("Manual run rejected or outcome unconfirmed.") from None


class ReviewedOperationInput(BaseModel):
    """Correlation to a trusted host-owned exact review; not an approval token."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    review_fingerprint: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class DeploymentOperationInput(ReviewedOperationInput):
    operation_id: Annotated[str, Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")]


class ReviewChangeSummary(BaseModel):
    entity_type: str
    entity_id: int
    field: str


class ReviewImpactSummary(BaseModel):
    scope: str
    scope_id: int | None
    action: str


class ReviewSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    review_fingerprint: str
    changes: tuple[ReviewChangeSummary, ...]
    impacts: tuple[ReviewImpactSummary, ...] = ()
    blockers: tuple[str, ...] = ()
    executable: Literal[False] = False
    persisted: Literal[False] = False


def _review_summary(result, *, operation):
    from app.native_mcp.configuration_review import ConfigurationReview, FieldChange, ConfigurationImpact
    from app.native_mcp.deployment_action_review import DeploymentActionReview
    blockers = ()
    if type(result) is DeploymentActionReview:
        if result.operation != operation or result.executable or result.activated:
            raise ValueError("invalid deployment review")
        blockers = result.blockers
        result = result.review
        operation = "deployment"
    if type(result) is not ConfigurationReview or result.operation != operation or result.persisted:
        raise ValueError("invalid configuration review")
    if any(type(c) not in (FieldChange, ConfigurationImpact) for c in result.changes):
        raise ValueError("unsupported review change")
    # Never serialize the trusted review's private draft/prepared/factory
    # fields, or generic before/after text from live configuration.
    return ReviewSummary(review_fingerprint=result.fingerprint,
        changes=tuple(ReviewChangeSummary(entity_type=c.entity_type, entity_id=c.entity_id,
                                         field=c.field) for c in result.changes if type(c) is FieldChange),
        impacts=tuple(ReviewImpactSummary(scope=c.scope, scope_id=c.scope_id, action=c.action)
                      for c in result.changes if type(c) is ConfigurationImpact),
        blockers=blockers)


def register_reviewed_lifecycle_tools(server, *, review_update, review_rollback, review_deployment,
                                     update_topology, rollback, deploy, run_reviewed,
                                     read_deploy, read_run, read_rollback):
    """Opt-in typed adapters for trusted, independently authorized providers.

    Never register this family on the read-grant app. A provider must
    retain and resolve the exact review, bind the authenticated actor,
    reject unverified evidence, and return committed/reconciled results.
    No grant, approval, runtime receipt or authorization is minted here.
    """
    from app.native_mcp.topology_update import TopologyUpdateDraft, TopologyUpdateReceipt
    from app.native_mcp.revision_rollback import RollbackDraft, RollbackReceipt
    from app.native_mcp.deployment_preflight import DeploymentReference
    from app.native_mcp.deployment_action_review import CheckpointReference
    from app.runtime.deploy_commit import DeployCommitReceipt
    from app.runtime.manual_run_attempt import ManualRunEvidence

    if not all(callable(fn) for fn in (review_update, review_rollback, review_deployment,
            update_topology, rollback, deploy, run_reviewed, read_deploy, read_run, read_rollback)):
        raise ValueError("explicit reviewed lifecycle providers required")
    write = ToolAnnotations(read_only_hint=False, destructive_hint=False,
                            idempotent_hint=False, open_world_hint=False)
    execution = ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                idempotent_hint=False, open_world_hint=True)
    read = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                           idempotent_hint=True, open_world_hint=False)

    async def call(provider, *args):
        try:
            return await provider(*args)
        except Exception:
            raise ToolError("Reviewed operation rejected or outcome unconfirmed.") from None

    @server.tool(annotations=read)
    async def review_topology_update(
        draft: Annotated[TopologyUpdateDraft, BeforeValidator(_wire_model(TopologyUpdateDraft))]
    ) -> ReviewSummary:
        """Obtain exact host-owned review metadata; no approval or write."""
        try:
            return _review_summary(await review_update(draft), operation="topology.update")
        except Exception:
            raise ToolError("Topology review unavailable or stale.") from None

    @server.tool(annotations=read)
    async def review_configuration_rollback(
        draft: Annotated[RollbackDraft, BeforeValidator(_wire_model(RollbackDraft))]
    ) -> ReviewSummary:
        """Prepare a host-owned exact rollback review; no authorization or apply."""
        try:
            return _review_summary(await review_rollback(draft), operation="revision.scalar_rollback")
        except Exception:
            raise ToolError("Rollback review unavailable or stale.") from None

    @server.tool(annotations=read)
    async def review_saved_deployment(
        reference: Annotated[DeploymentReference, BeforeValidator(_wire_model(DeploymentReference))],
        operation: Literal["deploy", "run_once"],
        checkpoint: Annotated[CheckpointReference, BeforeValidator(_wire_model(CheckpointReference))] | None,
    ) -> ReviewSummary:
        """Review the exact saved revisions, owned sample and checkpoint; retain blockers."""
        try:
            return _review_summary(await review_deployment(reference, operation, checkpoint),
                                   operation=operation)
        except Exception:
            raise ToolError("Deployment review unavailable or stale.") from None

    @server.tool(annotations=write)
    async def update_disabled_topology(
        draft: Annotated[TopologyUpdateDraft, BeforeValidator(_wire_model(TopologyUpdateDraft))],
        review: ReviewedOperationInput,
    ) -> TopologyUpdateReceipt:
        """Apply the exact approved stopped-topology change."""
        return await call(update_topology, draft, review)

    @server.tool(annotations=write)
    async def apply_configuration_rollback(
        draft: Annotated[RollbackDraft, BeforeValidator(_wire_model(RollbackDraft))],
        review: ReviewedOperationInput,
    ) -> RollbackReceipt:
        """Restore one reviewed safe historical scalar; no checkpoint rewind."""
        return await call(rollback, draft, review)

    @server.tool(annotations=execution)
    async def deploy_reviewed_stream(
        reference: Annotated[DeploymentReference, BeforeValidator(_wire_model(DeploymentReference))],
        operation: DeploymentOperationInput,
    ) -> DeployCommitReceipt:
        """Commit an independently approved and fully evidenced selected topology."""
        return await call(deploy, reference, operation)

    @server.tool(annotations=execution)
    async def run_reviewed_stream_once(
        reference: Annotated[DeploymentReference, BeforeValidator(_wire_model(DeploymentReference))],
        checkpoint: Annotated[CheckpointReference, BeforeValidator(_wire_model(CheckpointReference))] | None,
        operation: DeploymentOperationInput,
    ) -> ManualRunEvidence:
        """Run one approved cycle with an exact checkpoint and stable attempt ID."""
        return await call(run_reviewed, reference, checkpoint, operation)

    @server.tool(annotations=read)
    async def get_deploy_commit_receipt(
        reference: Annotated[DeploymentReference, BeforeValidator(_wire_model(DeploymentReference))],
        operation: DeploymentOperationInput,
    ) -> DeployCommitReceipt | None:
        """Read actor-bound historical catalog commit evidence, not delivery proof."""
        return await call(read_deploy, reference, operation)

    @server.tool(annotations=read)
    async def get_manual_run_outcome(stream_id: PositiveId, operation: DeploymentOperationInput) -> ManualRunEvidence:
        """Read exact persisted lifecycle evidence; uncertain is never a safe retry."""
        return await call(read_run, stream_id, operation)

    @server.tool(annotations=read)
    async def get_configuration_rollback_receipt(
        draft: Annotated[RollbackDraft, BeforeValidator(_wire_model(RollbackDraft))],
        review: ReviewedOperationInput,
    ) -> RollbackReceipt | None:
        """Read historical exact actor/draft/fingerprint-bound rollback evidence."""
        return await call(read_rollback, draft, review)

def register_product_effect_tools(server, *, session, request_provider, prepare_provider=None):
    """Concrete trusted-host binding, deliberately not called by the read resource.

    request_provider obtains the current authenticated human request from the
    host, not from MCP arguments or read-grant claims. Host UI/approval event
    is separate and calls session.approve on the exact displayed draft.
    """
    import anyio
    from functools import partial
    from app.native_mcp.product_effects import ProductEffectSession
    from app.native_mcp.discovery_analysis import RecordSelection, SelectedSample
    from app.native_mcp.discovery_session import EventCheckpointChoice, EventCheckpointPlan

    if type(session) is not ProductEffectSession or not callable(request_provider):
        raise ValueError("trusted product effect context required")

    if prepare_provider is not None and not callable(prepare_provider):
        raise ValueError("explicit host prepare provider required")

    async def prepare_exact(kind,draft,**kwargs):
        if prepare_provider is not None:
            return await prepare_provider(kind,draft,**kwargs)
        return await invoke(session.prepare,kind,draft,**kwargs)

    async def invoke(method, *args, **kwargs):
        # Blocking DB and network work stays off the MCP event loop.
        request = await request_provider()
        return await anyio.to_thread.run_sync(partial(method, *args, request=request, **kwargs))

    def existing_effect(kind):
        async def run(draft):
            return await invoke(session.execute_approved, kind, draft)
        return run

    def reviewed_effect(kind):
        async def run(draft, review):
            return await invoke(session.execute, kind, draft, review.review_fingerprint)
        return run

    async def preview(reference):
        result = (await invoke(session.preview, reference)).result
        return RoutePreviewSummary(route_id=reference.route_id,
            preview_event_count=result.preview_event_count,
            preview_message_count=len(result.preview_messages),
            delivery_allowed=result.delivery_allowed)

    register_configuration_tools(server, create_connector=existing_effect("connector.create"),
        discover=existing_effect("source.discover"), apply_topology=existing_effect("topology.create"))
    register_processing_tools(server, apply_transform=existing_effect("transform.configure"),
        apply_governance=existing_effect("governance.create"), preview=preview)
    # Never expose the older unbound Run Now adapter from the product session.
    register_execution_tools(server, test_delivery=existing_effect("fixture.test_delivery"))

    async def review_update(draft):
        return await prepare_exact("topology.update",draft)

    async def review_rollback(draft):
        return await prepare_exact("revision.scalar_rollback",draft)

    async def review_deployment(reference, operation, checkpoint):
        return await prepare_exact(operation,reference,checkpoint=checkpoint)

    async def deploy(reference, operation):
        return await invoke(session.execute, "deploy", reference, operation.review_fingerprint,
                            operation_id=operation.operation_id)

    async def run_reviewed(reference, checkpoint, operation):
        return await invoke(session.execute, "run_once", reference, operation.review_fingerprint,
                            operation_id=operation.operation_id, checkpoint=checkpoint)

    async def read_deploy(reference, operation):
        return await invoke(session.read_deploy, reference, operation.operation_id, operation.review_fingerprint)

    async def read_run(stream_id, operation):
        return await invoke(session.read_run, stream_id, operation.operation_id, operation.review_fingerprint)

    async def read_rollback(draft, review):
        return await invoke(session.read_rollback, draft, review.review_fingerprint)

    register_reviewed_lifecycle_tools(server, review_update=review_update,
        review_rollback=review_rollback, review_deployment=review_deployment,
        update_topology=reviewed_effect("topology.update"),
        rollback=reviewed_effect("revision.scalar_rollback"), deploy=deploy, run_reviewed=run_reviewed,
        read_deploy=read_deploy, read_run=read_run, read_rollback=read_rollback)

    read = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                           idempotent_hint=False, open_world_hint=False)

    async def prepare(kind, draft):
        try:
            return _review_summary(await prepare_exact(kind,draft), operation=kind)
        except Exception:
            raise ToolError("Configuration review unavailable or stale.") from None

    @server.tool(annotations=read)
    async def review_http_connector(draft: HttpConnectorDraft) -> ReviewSummary:
        """Prepare stopped Connector creation for separate host approval."""
        return await prepare("connector.create", draft)

    @server.tool(annotations=read)
    async def review_disabled_topology(
        draft: Annotated[TopologyDraft, BeforeValidator(_wire_model(TopologyDraft))]
    ) -> ReviewSummary:
        """Review the exact stopped topology and existing owned sample."""
        return await prepare("topology.create", draft)

    @server.tool(annotations=read)
    async def review_transform_configuration(
        draft: Annotated[TransformDraft, BeforeValidator(_wire_model(TransformDraft))]
    ) -> ReviewSummary:
        """Review global/per-Route configuration impact without writing."""
        return await prepare("transform.configure", draft)

    @server.tool(annotations=read)
    async def review_governance_configuration(
        draft: Annotated[GovernanceDraft, BeforeValidator(_wire_model(GovernanceDraft))]
    ) -> ReviewSummary:
        """Review explicit rule creation and structural impact without writing."""
        return await prepare("governance.create", draft)

    @server.tool(annotations=read)
    async def select_discovered_records(reference: SavedHttpConnectorReference,
                                        selection: RecordSelection) -> SelectedSample:
        """Select record paths and Union Schema from the host-owned bounded sample."""
        try:
            return await invoke(session.select_records, reference, selection)
        except Exception:
            raise ToolError("Owned discovery sample unavailable or stale.") from None

    @server.tool(annotations=read)
    async def plan_discovered_checkpoint(reference: SavedHttpConnectorReference,
                                         selection: RecordSelection, choice: EventCheckpointChoice) -> EventCheckpointPlan:
        """Validate a declared per-event checkpoint candidate; no vendor execution."""
        try:
            return await invoke(session.plan_checkpoint, reference, selection, choice)
        except Exception:
            raise ToolError("Checkpoint candidate unavailable or unsupported.") from None

    from app.native_mcp.vendor_cursor import CursorProbeDraft
    from app.native_mcp.deployment_preflight import DeploymentReference

    class CursorProbeSummary(BaseModel):
        record_count: int
        suffix_count: int
        vendor_request_tested: Literal[True] = True
        persisted: Literal[False] = False
        checkpoint_advanced: Literal[False] = False

    class RuntimeProbeSummary(BaseModel):
        record_count: int
        profile: Literal["STATIC_FULL_POLL","EXCLUSIVE_NUMERIC_CURSOR"]
        request_observed: Literal[True] = True
        sync_position_verified: Literal[True] = True
        persisted: Literal[False] = False

    class PendingReviewStatus(BaseModel):
        kind: str
        review_fingerprint: str
        approved: bool
        operation_id: str | None

    @server.tool(annotations=read)
    async def get_pending_effect_review() -> PendingReviewStatus | None:
        """Read correlation/status only. A separate authenticated human host decides."""
        return await invoke(session.pending_status)

    @server.tool(annotations=read)
    async def review_http_source_discovery(draft: HttpDiscoveryDraft) -> ReviewSummary:
        """Review bounded source discovery using an independently host-approved target."""
        return await prepare("source.discover",draft)

    @server.tool(annotations=read)
    async def review_vendor_cursor(draft: Annotated[CursorProbeDraft,BeforeValidator(_wire_model(CursorProbeDraft))]) -> ReviewSummary:
        """Review actual numeric-cursor requests; the host supplies network authority."""
        return await prepare("source.cursor_probe",draft)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True,destructive_hint=False,
                    idempotent_hint=False,open_world_hint=True))
    async def test_reviewed_vendor_cursor(
        draft: Annotated[CursorProbeDraft,BeforeValidator(_wire_model(CursorProbeDraft))],
        review: ReviewedOperationInput
    ) -> CursorProbeSummary:
        """Execute the separately approved bounded vendor test, never save a checkpoint."""
        try:
            result=await invoke(session.execute,"source.cursor_probe",draft,review.review_fingerprint)
            return CursorProbeSummary(record_count=result.record_count,suffix_count=result.suffix_count)
        except Exception:
            raise ToolError("Vendor cursor test rejected or unconfirmed.") from None

    @server.tool(annotations=read)
    async def review_runtime_source_probe(
        reference: Annotated[DeploymentReference,BeforeValidator(_wire_model(DeploymentReference))],
        operation: Literal["deploy","run_once"]
    ) -> ReviewSummary:
        """Review an actual saved Runtime request at its current position."""
        kind="source.runtime_probe" if operation=="deploy" else "source.runtime_probe_run_once"
        return await prepare(kind,reference)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True,destructive_hint=False,
                    idempotent_hint=False,open_world_hint=True))
    async def test_reviewed_runtime_source(
        reference: Annotated[DeploymentReference,BeforeValidator(_wire_model(DeploymentReference))],
        operation: Literal["deploy","run_once"], review: ReviewedOperationInput
    ) -> RuntimeProbeSummary:
        """Run the separately approved exact source request; no delivery or checkpoint write."""
        kind="source.runtime_probe" if operation=="deploy" else "source.runtime_probe_run_once"
        try:
            result=await invoke(session.execute,kind,reference,review.review_fingerprint)
            return RuntimeProbeSummary(record_count=result.record_count,profile=result.profile)
        except Exception:
            raise ToolError("Runtime source probe rejected or unconfirmed.") from None

    @server.tool(annotations=read)
    async def review_destination_test_delivery(
        draft: Annotated[TestDeliveryDraft,BeforeValidator(_wire_model(TestDeliveryDraft))]
    ) -> ReviewSummary:
        """Review synthetic test send to a saved, independently host-owned receiver."""
        return await prepare("fixture.test_delivery",draft)
