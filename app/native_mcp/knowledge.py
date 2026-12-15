"""Bounded, static product schema and architecture references.

These are source-code contracts, not customer configuration, complete
validation rules, or permission to execute REST operations.
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.streams.schemas import StreamCreate, StreamUpdate
from app.routes.schemas import RouteCreate, RouteUpdate
from app.destinations.schemas import DestinationCreate, DestinationUpdate
from app.protection.schemas import ProtectionRuleDirectEntry
from app.classification.schemas import ClassificationRuleCreateRequest
from app.connectors.schemas import ConnectorCreate, ConnectorUpdate
from app.sources.schemas import SourceCreate, SourceUpdate
from app.runtime.schemas import (
    RuntimeMappingSaveRequest, RuntimeEnrichmentSaveRequest,
    RouteMappingUISaveRequest, RouteEnrichmentUISaveRequest,
    RuntimeRouteFormatterSaveRequest, StreamDeduplicationSaveRequest,
    StreamIncrementalFetchSaveRequest,
)
from app.protection.policy_schemas import PolicyRuleCreateRequest
from app.route_protection.schemas import RouteProtectionRuleCreateRequest
from app.route_classification.schemas import RouteClassificationRuleCreateRequest
from app.route_policy.schemas import RoutePolicyRuleCreateRequest

# The largest current connector model is ~13 KiB; bound the complete
# serialized reference, rather than truncating a schema into invalid JSON.
MAX_SCHEMA_REFERENCE_BYTES = 16 * 1024

SchemaName = Literal[
    "stream_create", "stream_update", "route_create", "route_update",
    "destination_create", "destination_update", "protection_rule", "classification_rule",
    "connector_create", "connector_update", "source_create", "source_update",
    "stream_mapping", "stream_enrichment", "route_mapping", "route_enrichment",
    "route_formatter", "stream_deduplication", "stream_incremental_fetch",
    "stream_policy", "route_protection", "route_classification", "route_policy",
]

_MODELS = {
    "stream_create": StreamCreate,
    "stream_update": StreamUpdate,
    "route_create": RouteCreate,
    "route_update": RouteUpdate,
    "destination_create": DestinationCreate,
    "destination_update": DestinationUpdate,
    "protection_rule": ProtectionRuleDirectEntry,
    "classification_rule": ClassificationRuleCreateRequest,
    "connector_create": ConnectorCreate,
    "connector_update": ConnectorUpdate,
    "source_create": SourceCreate,
    "source_update": SourceUpdate,
    "stream_mapping": RuntimeMappingSaveRequest,
    "stream_enrichment": RuntimeEnrichmentSaveRequest,
    "route_mapping": RouteMappingUISaveRequest,
    "route_enrichment": RouteEnrichmentUISaveRequest,
    "route_formatter": RuntimeRouteFormatterSaveRequest,
    "stream_deduplication": StreamDeduplicationSaveRequest,
    "stream_incremental_fetch": StreamIncrementalFetchSaveRequest,
    "stream_policy": PolicyRuleCreateRequest,
    "route_protection": RouteProtectionRuleCreateRequest,
    "route_classification": RouteClassificationRuleCreateRequest,
    "route_policy": RoutePolicyRuleCreateRequest,
}

class SchemaReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: SchemaName
    model_name: str
    json_schema: dict
    executable: Literal[False] = False
    complete_validation_contract: Literal[False] = False

def schema_reference(name: SchemaName) -> SchemaReference:
    if type(name) is not str or name not in _MODELS:
        raise ValueError("unsupported schema reference")
    model = _MODELS[name]
    reference = SchemaReference(name=name, model_name=model.__name__, json_schema=model.model_json_schema())
    if len(reference.model_dump_json().encode("utf-8")) > MAX_SCHEMA_REFERENCE_BYTES:
        raise ValueError("schema reference exceeds output budget")
    return reference

class ProductKnowledge(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    authority: Literal["DATA-RELAY-CONTROL-NATIVE-MCP-CHARTER"] = "DATA-RELAY-CONTROL-NATIVE-MCP-CHARTER"
    execution_unit: Literal["Stream"] = "Stream"
    processing_unit: Literal["Route"] = "Route"
    topology: Literal["One Stream -> many Routes -> many Destinations"] = "One Stream -> many Routes -> many Destinations"
    destination_first: Literal[True] = True
    inheritance: Literal["Global inheritance / Route override"] = "Global inheritance / Route override"
    checkpoint: Literal["after required delivery"] = "after required delivery"
    preview_sends_data: Literal[False] = False
    preview_advances_checkpoint: Literal[False] = False
    runtime_requires_mcp: Literal[False] = False
    apply_requires_validated_revision: Literal[True] = True
    write_tools_exposed: Literal[False] = False
    schema_references: list[SchemaName]

def product_knowledge() -> ProductKnowledge:
    return ProductKnowledge(schema_references=list(_MODELS))
