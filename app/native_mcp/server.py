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


def build_catalog_probe(provider) -> Starlette:
    """Isolated SDK catalog; provider is an explicitly trusted test adapter.

    No incoming bearer is forwarded and no public mount is registered.
    All operations must be reauthorized by the existing product service.
    Inventory providers must return an already bounded ProviderPage;
    the identity operation returns the current product identity.
    """
    from app.native_mcp.catalog import (
        Operation, Page, ConnectorItem, SourceItem, StreamItem, DestinationItem,
        RouteItem, TemplateItem, Capabilities, SupportedTypes, page_from_backend, capabilities, supported_types,
        PageOffset, PageSize,
    )
    from mcp.server.mcpserver.exceptions import ToolError

    from app.native_mcp.knowledge import (
        SchemaName, SchemaReference, ProductKnowledge, schema_reference, product_knowledge,
    )

    server = MCPServer("DataRelay Control", instructions="Read-only isolated product catalog. No mutations.")
    annotations = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                                  idempotent_hint=True, open_world_hint=False)

    async def read(operation, offset, limit):
        try:
            return page_from_backend(operation, await provider(operation, offset, limit), offset, limit)
        except Exception:
            raise ToolError("Catalog unavailable or not authorized.") from None

    @server.tool(annotations=annotations)
    async def list_connector_inventory(offset: PageOffset = 0, limit: PageSize = 50) -> Page[ConnectorItem]:
        return await read(Operation.CONNECTORS, offset, limit)

    @server.tool(annotations=annotations)
    async def list_source_inventory(offset: PageOffset = 0, limit: PageSize = 50) -> Page[SourceItem]:
        return await read(Operation.SOURCES, offset, limit)

    @server.tool(annotations=annotations)
    async def list_stream_inventory(offset: PageOffset = 0, limit: PageSize = 50) -> Page[StreamItem]:
        return await read(Operation.STREAMS, offset, limit)

    @server.tool(annotations=annotations)
    async def list_destination_inventory(offset: PageOffset = 0, limit: PageSize = 50) -> Page[DestinationItem]:
        return await read(Operation.DESTINATIONS, offset, limit)

    @server.tool(annotations=annotations)
    async def list_route_inventory(offset: PageOffset = 0, limit: PageSize = 50) -> Page[RouteItem]:
        return await read(Operation.ROUTES, offset, limit)

    @server.tool(annotations=annotations)
    async def list_template_inventory(offset: PageOffset = 0, limit: PageSize = 50) -> Page[TemplateItem]:
        """List static integration template identifiers and types, excluding defaults and credentials."""
        return await read(Operation.TEMPLATES, offset, limit)

    async def current_capabilities():
        try:
            return capabilities(await provider(Operation.IDENTITY))
        except Exception:
            raise ToolError("Current product identity unavailable or not authorized.") from None

    @server.tool(annotations=annotations)
    async def get_control_capabilities() -> Capabilities:
        """Current product capabilities, not grants to unregistered MCP writes."""
        return await current_capabilities()

    @server.tool(annotations=annotations)
    async def get_supported_types() -> SupportedTypes:
        """Product schema enum vocabulary, not full authoring schema."""
        await current_capabilities()
        return supported_types()

    @server.tool(annotations=annotations)
    async def get_authoring_schema(name: SchemaName) -> SchemaReference:
        """Read static REST model schema metadata; this is not an executable tool or complete validation."""
        await current_capabilities()
        try:
            return schema_reference(name)
        except Exception:
            raise ToolError("Schema reference unavailable.") from None

    @server.tool(annotations=annotations)
    async def get_product_knowledge() -> ProductKnowledge:
        """Read the existing Control architecture contract and available schema references."""
        await current_capabilities()
        return product_knowledge()

    return server.streamable_http_app(
        streamable_http_path="/mcp", json_response=True, stateless_http=True,
        max_request_body_size=16 * 1024, host="127.0.0.1",
    )
