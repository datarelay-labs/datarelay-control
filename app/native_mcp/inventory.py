"""Positive, bounded projection of the existing Control connector read API.

This module does not grant access. The caller must first complete current
product authorization for GET /connectors/ with the bound identity. Never
use an anonymous or development-header result to supply MCP data.
"""
from collections.abc import Sequence
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field
from app.connectors.schemas import ConnectorRead, ConnectorType, SourceType

from app.catalog_pagination import MAX_CATALOG_PAGE_SIZE, MAX_CATALOG_OFFSET

MAX_PAGE_SIZE = MAX_CATALOG_PAGE_SIZE
PageSize = Annotated[int, Field(strict=True, ge=1, le=MAX_PAGE_SIZE)]
PageOffset = Annotated[int, Field(strict=True, ge=0, le=MAX_CATALOG_OFFSET)]


class ConnectorInventoryItem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: int
    connector_type: ConnectorType
    source_type: SourceType
    source_id: int | None
    stream_count: int


class ConnectorInventoryPage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    items: list[ConnectorInventoryItem]
    total: int
    next_offset: int | None


def project_connector_inventory(rows: Sequence[ConnectorRead], *, offset: int = 0,
                                limit: int = 50) -> ConnectorInventoryPage:
    if type(offset) is not int or not 0 <= offset <= MAX_CATALOG_OFFSET:
        raise ValueError("invalid offset")
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError("invalid limit")
    # No generic serialization or redaction of the source object. User
    # free-text names, descriptions, endpoints, auth, headers, error strings
    # and sample payloads are all excluded from this first bounded contract.
    items = [
        ConnectorInventoryItem(
            id=row.id, connector_type=row.connector_type, source_type=row.source_type,
            source_id=row.source_id, stream_count=row.stream_count,
        )
        for row in rows[offset:offset + limit]
    ]
    end = offset + len(items)
    return ConnectorInventoryPage(items=items, total=len(rows),
                                  next_offset=end if end < len(rows) else None)
