"""Explicit read-only MCP operation catalog. No public mount or OAuth issuer.

A trusted provider must execute existing authenticated Control GET operations.
The operation enum is internal, never a caller-supplied URL or HTTP method.
"""
from enum import StrEnum
from dataclasses import dataclass
from typing import Literal, get_args, Annotated
from pydantic import BaseModel, ConfigDict, Field
from app.connectors.schemas import AuthType, ConnectorType, SourceType
from app.destinations.schemas import DestinationTypeLiteral
from app.routes.schemas import RouteFailurePolicy
from app.native_mcp.inventory import PageSize, PageOffset
from app.catalog_pagination import CatalogPage

class Operation(StrEnum):
    CONNECTORS = "connectors"
    SOURCES = "sources"
    STREAMS = "streams"
    DESTINATIONS = "destinations"
    ROUTES = "routes"
    IDENTITY = "identity"
    TEMPLATES = "templates"

_PATHS = {
    Operation.CONNECTORS: "/connectors/",
    Operation.SOURCES: "/sources/",
    Operation.STREAMS: "/streams/",
    Operation.DESTINATIONS: "/destinations/",
    Operation.ROUTES: "/routes/",
    Operation.IDENTITY: "/auth/whoami",
    Operation.TEMPLATES: "/templates/",
}

def target_path(operation: Operation, prefix: str) -> str:
    if type(operation) is not Operation:
        raise ValueError("unknown catalog operation")
    return prefix.rstrip("/") + _PATHS[operation]

class Item(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)
    id: int

class ConnectorItem(Item):
    connector_type: ConnectorType
    source_type: SourceType
    source_id: int | None
    stream_count: int

class SourceItem(Item):
    connector_id: int
    source_type: SourceType
    enabled: bool

class StreamItem(Item):
    connector_id: int
    source_id: int
    enabled: bool
    polling_interval: int

class DestinationItem(Item):
    destination_type: DestinationTypeLiteral
    enabled: bool

class RouteItem(Item):
    stream_id: int
    destination_id: int
    enabled: bool
    failure_policy: RouteFailurePolicy

class TemplateItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    template_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$", min_length=1, max_length=128)]
    source_type: SourceType
    auth_type: AuthType

class Page[T: BaseModel](BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    items: list[T]
    total: int
    next_offset: int | None

_MODELS = {
    Operation.CONNECTORS: ConnectorItem,
    Operation.SOURCES: SourceItem,
    Operation.STREAMS: StreamItem,
    Operation.DESTINATIONS: DestinationItem,
    Operation.ROUTES: RouteItem,
    Operation.TEMPLATES: TemplateItem,
}

@dataclass(frozen=True)
class ProviderPage:
    """A bounded result from the existing product GET API."""
    rows: list
    total: int

def page_from_backend(operation: Operation, result: ProviderPage, offset: int, limit: int):
    if type(operation) is not Operation or operation not in _MODELS:
        raise ValueError("invalid inventory operation")
    if limit is None:
        raise ValueError("backend page requires a limit")
    CatalogPage(offset, limit)
    if type(result) is not ProviderPage or type(result.rows) is not list:
        raise ValueError("expected bounded backend page")
    if type(result.total) is not int or result.total < 0:
        raise ValueError("invalid inventory total")
    # Refuse inconsistent results (e.g. concurrent deletion between the count
    # and page query); the caller can repeat the read. Not a snapshot cursor.
    expected = min(limit, max(0, result.total - offset))
    if len(result.rows) != expected:
        raise ValueError("inconsistent backend page")
    model = _MODELS[operation]
    items = [model.model_validate({key: row[key] for key in model.model_fields})
             for row in result.rows]
    end = offset + len(items)
    return Page[model](items=items, total=result.total,
                       next_offset=end if end < result.total else None)

def page(operation: Operation, rows: object, offset: int, limit: int):
    """Legacy projection helper for in-memory reference fixtures."""
    if limit is None:
        raise ValueError("inventory page requires a limit")
    CatalogPage(offset, limit)
    if type(rows) is not list:
        raise ValueError("invalid inventory response")
    return page_from_backend(operation, ProviderPage(rows[offset:offset+limit], len(rows)), offset, limit)

Role = Literal["ADMINISTRATOR", "OPERATOR", "CONNECTOR_OPERATOR", "GOVERNANCE_OPERATOR",
               "GOVERNANCE_REVIEWER", "GOVERNANCE_APPROVER", "GOVERNANCE_AUDITOR", "VIEWER"]

class Capabilities(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    role: Role
    workspace_mutations: bool
    runtime_stream_control: bool
    governance_read: bool
    governance_mutations: bool
    configuration_mutations_exposed: Literal[False] = False

def capabilities(identity: object) -> Capabilities:
    if type(identity) is not dict or identity.get("authenticated") is not True or identity.get("must_change_password") is not False:
        raise ValueError("current authenticated product identity required")
    flags = identity["capabilities"]
    return Capabilities(role=identity["role"], **{
        key: flags[key] for key in ("workspace_mutations", "runtime_stream_control",
                                   "governance_read", "governance_mutations")
    })

class SupportedTypes(BaseModel):
    connector_types: list[ConnectorType]
    source_types: list[SourceType]
    auth_types: list[AuthType]
    destination_types: list[DestinationTypeLiteral]
    route_failure_policies: list[RouteFailurePolicy]

def supported_types() -> SupportedTypes:
    # Derive from existing product literals, not a second authored enum set.
    return SupportedTypes(connector_types=list(get_args(ConnectorType)),
        source_types=list(get_args(SourceType)), auth_types=list(get_args(AuthType)),
        destination_types=list(get_args(DestinationTypeLiteral)),
        route_failure_policies=list(get_args(RouteFailurePolicy)))
