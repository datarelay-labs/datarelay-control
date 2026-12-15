"""SDK transport probe for MCP-01; no product identity or data access.

This factory is intentionally not mounted by app.main. It exposes only
public, static product design information. Authenticated tool dispatch,
credential binding and deployment remain separate work.
"""
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel
from starlette.applications import Starlette


class ControlContract(BaseModel):
    product: Literal["DataRelay Control"] = "DataRelay Control"
    qualification: Literal["transport_probe_only"] = "transport_probe_only"
    runtime_access: Literal[False] = False
    configuration_mutations: Literal[False] = False
    execution_unit: Literal["Stream"] = "Stream"
    processing_unit: Literal["Route"] = "Route"
    runtime_requires_mcp: Literal[False] = False


def build_contract_probe() -> Starlette:
    """Return a bounded, stateless test ASGI application, not a public API."""
    server = MCPServer(
        "DataRelay Control",
        instructions=(
            "Transport qualification only. This server has no live "
            "configuration, credentials, deployment or runtime access."
        ),
    )

    @server.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    def get_control_contract() -> ControlContract:
        """Read the static Control architecture and probe limitations."""
        return ControlContract()

    return server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        max_request_body_size=16 * 1024,
        host="127.0.0.1",
    )


def build_inventory_probe(provider) -> Starlette:
    """Unpublished MCP-01 integration fixture for an already authorized read.

    The provider must enforce current Control identity and target GET RBAC
    on EVERY call; it is not an authentication mechanism. No default provider,
    token passthrough, public product mount or mutation is implemented here.
    """
    from app.native_mcp.inventory import (
        ConnectorInventoryPage, PageOffset, PageSize, project_connector_inventory,
    )
    from mcp.server.mcpserver.exceptions import ToolError

    server = MCPServer(
        "DataRelay Control",
        instructions="Isolated connector inventory qualification. No write or runtime tools.",
    )

    @server.tool(annotations=ToolAnnotations(
        read_only_hint=True, destructive_hint=False,
        idempotent_hint=True, open_world_hint=False,
    ))
    async def list_connector_inventory(offset: PageOffset = 0, limit: PageSize = 50) -> ConnectorInventoryPage:
        """List bounded connector identifiers and supported types. No credentials or free text."""
        try:
            rows = await provider()
            return project_connector_inventory(rows, offset=offset, limit=limit)
        except Exception:
            # An upstream HTTP error, SQL exception or schema failure may
            # contain configuration or credentials. Never forward its text.
            raise ToolError("Connector inventory unavailable or not authorized.") from None

    return server.streamable_http_app(
        streamable_http_path="/mcp", json_response=True, stateless_http=True,
        max_request_body_size=16 * 1024, host="127.0.0.1",
    )
