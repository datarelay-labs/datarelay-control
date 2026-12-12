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
