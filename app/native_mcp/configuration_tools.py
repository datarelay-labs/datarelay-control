"""Typed configuration tool registration; no authority or default write provider.

Not installed on the read-grant resource server. A trusted host must authorize
each operation, establish sample ownership and exact-draft approval, and use
the existing product services. The registration itself grants no permission.
"""
import json
from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict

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
