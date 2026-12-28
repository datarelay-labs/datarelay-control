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
    server = MCPServer("DataRelay Control", instructions="Read-only isolated product catalog. No mutations.")
    return _build_catalog_app(server, provider)


def build_resource_catalog_probe(*, verifier, provider, issuer_url: str, resource_url: str,
                                 authoring_provider=None, transport_security=None) -> Starlette:
    """Isolated SDK resource-server qualification; not an OAuth issuer.

    The trusted verifier must establish the grant from authoritative test
    state. The provider receives a verified principal, not the bearer.
    This factory is not mounted by the product and has no default verifier.
    """
    from dataclasses import dataclass
    import time
    from mcp.server.auth.provider import AccessToken
    from mcp.server.auth.settings import AuthSettings
    from mcp.server.auth.middleware.auth_context import get_access_token

    if verifier is None or provider is None:
        raise ValueError("explicit verifier and provider required")
    auth = AuthSettings(
        issuer_url=issuer_url, resource_server_url=resource_url,
        required_scopes=["control.read"], validate_token_resource=True,
    )

    @dataclass(frozen=True)
    class Principal:
        issuer: str
        resource: str
        client_id: str
        subject: str
        grant_id: str

    def principal_from_access(access) -> Principal:
        claims = (access.claims or {}) if isinstance(access, AccessToken) else {}
        grant_id = claims.get("grant_id")
        if (not isinstance(access, AccessToken) or access.resource != resource_url
                or claims.get("iss") != issuer_url or not access.subject or not access.client_id
                or type(grant_id) is not str or not grant_id
                or type(access.expires_at) is not int or access.expires_at <= time.time()):
            raise ValueError("verified resource principal required")
        return Principal(issuer_url, resource_url, access.client_id, access.subject, grant_id)

    class BoundVerifier:
        async def verify_token(self, token: str):
            try:
                access = await verifier.verify_token(token)
                principal_from_access(access)
                return access
            except Exception:
                # No verifier exception or credential contents cross transport.
                return None

    async def bound_provider(operation, offset=None, limit=None):
        access = get_access_token()
        principal = principal_from_access(access)
        if "control.read" not in access.scopes:
            raise ValueError("read scope required")
        return await provider(principal, operation, offset, limit)

    server = MCPServer(
        "DataRelay Control", instructions="Isolated authenticated catalog qualification. No mutations.",
        auth=auth, token_verifier=BoundVerifier(),
    )
    async def bound_authoring_provider(operation, argument):
        access = get_access_token()
        principal = principal_from_access(access)
        if "control.read" not in access.scopes:
            raise ValueError("read scope required")
        return await authoring_provider(principal, operation, argument)

    return _build_catalog_app(server, bound_provider,
        authoring_provider=bound_authoring_provider if authoring_provider is not None else None,
        transport_security=transport_security)


def _build_catalog_app(server: MCPServer, provider, *, authoring_provider=None, transport_security=None) -> Starlette:
    register_catalog_tools(server,provider,authoring_provider=authoring_provider)
    return server.streamable_http_app(
        streamable_http_path="/mcp",json_response=True,stateless_http=True,
        max_request_body_size=16 * 1024,host="127.0.0.1",transport_security=transport_security,
    )


def register_catalog_tools(server,provider,*,authoring_provider=None,local_host=False):
    """Reuse bounded read catalog independently of the SDK transport."""
    from app.native_mcp.catalog import (
        Operation, Page, ConnectorItem, SourceItem, StreamItem, DestinationItem,
        RouteItem, TemplateItem, Capabilities, SupportedTypes, page_from_backend, capabilities, supported_types,
        PageOffset, PageSize,
    )
    from mcp.server.mcpserver.exceptions import ToolError

    from app.native_mcp.knowledge import (
        SchemaName, SchemaReference, ProductKnowledge, schema_reference, product_knowledge,
    )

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

    if not local_host:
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

    if authoring_provider is not None:
        from app.connectors.source_reference import PositiveId, SavedHttpConnectorReference
        from app.native_mcp.connector_plan import ConnectorPlanResult, HttpConnectorDraft
        from app.native_mcp.connector_reference import HttpDiscoveryDraft

        async def authoring(operation, argument):
            try:
                return await authoring_provider(operation, argument)
            except Exception:
                raise ToolError("Authoring request unavailable, stale or not authorized.") from None

        from app.native_mcp.runtime_diagnostics import RuntimeRead, RuntimeHealth, RuntimeMetrics, RuntimeLogs

        @server.tool(annotations=annotations)
        async def get_stream_runtime_health(query: RuntimeRead) -> RuntimeHealth:
            """Read existing stream and route health and delivery counts, without customer payloads."""
            return await authoring("runtime_health", query)

        @server.tool(annotations=annotations)
        async def get_stream_runtime_metrics(query: RuntimeRead) -> RuntimeMetrics:
            """Read existing stream metrics and per-route EPS for a rolling window."""
            return await authoring("runtime_metrics", query)

        @server.tool(annotations=annotations)
        async def get_stream_runtime_logs(query: RuntimeRead) -> RuntimeLogs:
            """Read recent structured delivery outcomes for one stream, without free-text logs or payloads."""
            return await authoring("runtime_logs", query)

        from typing import Annotated
        from pydantic import BeforeValidator
        from app.native_mcp.configuration_tools import _wire_model
        from app.native_mcp.revision_read import RevisionRead, RevisionPage, ScalarRollbackPreview, CheckpointRevisionRead
        from app.native_mcp.revision_rollback import RollbackDraft
        from app.native_mcp.deployment_preflight import DeploymentReference, DeploymentPreflight, DeploymentSelection

        @server.tool(annotations=annotations)
        async def get_checkpoint_revision(stream_id: PositiveId) -> CheckpointRevisionRead:
            """Read the current checkpoint reference or explicit absence, never its value."""
            return await authoring("checkpoint_revision", stream_id)

        @server.tool(annotations=annotations)
        async def list_configuration_revisions(query: RevisionRead) -> RevisionPage:
            """Read bounded historical revision metadata, without configuration payloads."""
            return await authoring("revision_history", query)

        @server.tool(annotations=annotations)
        async def preview_configuration_rollback(
            draft: Annotated[RollbackDraft, BeforeValidator(_wire_model(RollbackDraft))]
        ) -> ScalarRollbackPreview:
            """Compare a supported historical scalar with current configuration. No apply."""
            return await authoring("rollback_preview", draft)

        @server.tool(annotations=annotations)
        async def get_saved_deployment_reference(
            selection: Annotated[DeploymentSelection, BeforeValidator(_wire_model(DeploymentSelection))]
        ) -> DeploymentReference:
            """Capture current saved revisions for an explicitly selected set of Routes."""
            return await authoring("deployment_reference", selection)

        @server.tool(annotations=annotations)
        async def preflight_saved_deployment(
            reference: Annotated[DeploymentReference, BeforeValidator(_wire_model(DeploymentReference))]
        ) -> DeploymentPreflight:
            """Check the selected saved topology. No source test, approval, or activation."""
            return await authoring("deployment_preflight", reference)

        from app.native_mcp.cross_product import HttpOnboardingCandidate, HttpOnboardingPlan

        @server.tool(annotations=annotations)
        async def plan_cross_product_http_onboarding(candidate: HttpOnboardingCandidate) -> HttpOnboardingPlan:
            """Match optional Reach/Link hints to the exact product request; hints never authorize I/O."""
            return await authoring("plan_http_onboarding", candidate)

        @server.tool(annotations=annotations)
        async def validate_http_connector(draft: HttpConnectorDraft) -> ConnectorPlanResult:
            """Validate a declarative HTTP connector using the product builder. No save or network test."""
            return await authoring("validate_connector", draft)

        @server.tool(annotations=annotations)
        async def get_saved_http_connector_reference(connector_id: PositiveId) -> SavedHttpConnectorReference:
            """Read the exact saved HTTP Connector and Source revisions; no URLs, credentials or network access."""
            return await authoring("saved_reference", connector_id)

        @server.tool(annotations=annotations)
        async def validate_http_discovery(draft: HttpDiscoveryDraft) -> bool:
            """Check a GET discovery request against the current saved revisions and product schema. No request is sent."""
            return await authoring("validate_discovery", draft)
