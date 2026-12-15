"""Unmounted, metadata-only saved HTTP connector binding.

References are optimistic configuration tokens, not credentials or grants.
No network execution, database writes or public MCP operation is provided.
"""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.connectors.source_reference import (
    ConnectorReferenceRejected, SavedHttpConnectorReference,
    read_saved_http_reference, require_current_http_reference, valid_discovery_path,
)
from app.runtime.schemas import ConnectorAuthTestRequest, HttpApiTestRequest


class HttpDiscoveryDraft(BaseModel):
    """Restricted first request shape; not authority to access any endpoint."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    reference: SavedHttpConnectorReference
    endpoint: Annotated[str, Field(strict=True, min_length=1, max_length=512)]
    method: Literal["GET"] = "GET"

    @field_validator("endpoint")
    @classmethod
    def relative_path(cls, value):
        # No URL, query, fragments, percent escapes, path traversal, headers
        # or secret-bearing override. Broader endpoint grammar needs review.
        if not valid_discovery_path(value):
            raise ValueError("invalid relative path")
        return value


def prepare_discovery_requests(db, draft: HttpDiscoveryDraft):
    """Internal product-schema construction only, never execute these requests.

    The existing service must revalidate/bind the same Source at execution,
    enforce actual probe authorization, egress and response limits. A read
    grant does not authorize a network probe.
    """
    if type(draft) is not HttpDiscoveryDraft:
        raise ConnectorReferenceRejected()
    require_current_http_reference(db, draft.reference)
    return (
        ConnectorAuthTestRequest(connector_id=draft.reference.connector_id,
                                 method="GET", test_path=draft.endpoint),
        HttpApiTestRequest(connector_id=draft.reference.connector_id,
                           stream_config={"method": "GET", "endpoint": draft.endpoint},
                           fetch_sample=True),
    )
