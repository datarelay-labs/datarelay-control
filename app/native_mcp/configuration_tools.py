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
    async def apply_disabled_topology(draft: TopologyDraft) -> TopologyReceipt:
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


def register_execution_tools(server, *, test_delivery, run_once):
    """Explicit authorized callbacks only; no default activation or write grant."""
    if not all(callable(fn) for fn in (test_delivery, run_once)):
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


class ReviewSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    review_fingerprint: str
    changes: tuple[ReviewChangeSummary, ...]
    blockers: tuple[str, ...] = ()
    executable: Literal[False] = False
    persisted: Literal[False] = False


def _review_summary(result, *, operation):
    from app.native_mcp.configuration_review import ConfigurationReview, FieldChange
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
    if any(type(c) is not FieldChange for c in result.changes):
        raise ValueError("unsupported review change")
    # Never serialize the trusted review's private draft/prepared/factory
    # fields, or generic before/after text from live configuration.
    return ReviewSummary(review_fingerprint=result.fingerprint,
        changes=tuple(ReviewChangeSummary(entity_type=c.entity_type, entity_id=c.entity_id,
                                         field=c.field) for c in result.changes),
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
