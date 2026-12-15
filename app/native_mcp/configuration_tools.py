"""Typed configuration tool registration; no authority or default write provider.

Not installed on the read-grant resource server. A trusted host must authorize
each operation, establish sample ownership and exact-draft approval, and use
the existing product services. The registration itself grants no permission.
"""
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from app.connectors.source_reference import SavedHttpConnectorReference
from app.native_mcp.connector_plan import HttpConnectorDraft
from app.native_mcp.connector_reference import HttpDiscoveryDraft
from app.native_mcp.discovery_analysis import DiscoveryCandidates
from app.native_mcp.topology_plan import TopologyDraft
from app.native_mcp.topology_transaction import TopologyReceipt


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
