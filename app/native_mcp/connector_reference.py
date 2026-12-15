"""Unmounted, metadata-only saved HTTP connector binding.

References are optimistic configuration tokens, not credentials or grants.
No network execution, database writes or public MCP operation is provided.
"""
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from app.config_concurrency import as_utc
from app.connectors.models import Connector
from app.sources.models import Source
from app.runtime.schemas import ConnectorAuthTestRequest, HttpApiTestRequest


PositiveId = Annotated[int, Field(strict=True, ge=1, le=2147483647)]


class ConnectorReferenceRejected(ValueError):
    """Fixed error; never disclose saved configuration or arbitrary input."""

    def __init__(self):
        super().__init__("CONNECTOR_REFERENCE_UNAVAILABLE_OR_STALE")


class SavedHttpConnectorReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    connector_id: PositiveId
    source_id: PositiveId
    connector_updated_at: AwareDatetime
    source_updated_at: AwareDatetime
    source_type: Literal["HTTP_API_POLLING"] = "HTTP_API_POLLING"


def read_saved_http_reference(db, connector_id: int) -> SavedHttpConnectorReference:
    """Read only metadata, after the caller checks current product read authority.

    REST connector and preview services differ in their primary-source
    selection for multi-source connectors. Until an explicit Source binding
    is supported end to end, reject ambiguity rather than use another Source.
    """
    if type(connector_id) is not int or not 1 <= connector_id <= 2147483647:
        raise ConnectorReferenceRejected()
    c, s = Connector.__table__, Source.__table__
    rows = db.execute(
        select(c.c.id.label("connector_id"), s.c.id.label("source_id"),
               c.c.updated_at.label("connector_updated_at"),
               s.c.updated_at.label("source_updated_at"), s.c.source_type)
        .select_from(c.join(s, s.c.connector_id == c.c.id))
        .where(c.c.id == connector_id).order_by(s.c.id).limit(2)
    ).mappings().all()
    if len(rows) != 1 or rows[0]["source_type"] != "HTTP_API_POLLING":
        raise ConnectorReferenceRejected()
    row = dict(rows[0])
    if row["connector_updated_at"] is None or row["source_updated_at"] is None:
        raise ConnectorReferenceRejected()
    row["connector_updated_at"] = as_utc(row["connector_updated_at"])
    row["source_updated_at"] = as_utc(row["source_updated_at"])
    return SavedHttpConnectorReference.model_validate(row)


def require_current_http_reference(db, reference: SavedHttpConnectorReference) -> None:
    """Recheck both revisions and the owned Source; no authorization implied."""
    if type(reference) is not SavedHttpConnectorReference:
        raise ConnectorReferenceRejected()
    if read_saved_http_reference(db, reference.connector_id) != reference:
        raise ConnectorReferenceRejected()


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
        import re
        if value == "/":
            return value
        if not re.fullmatch(r"/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*/?", value):
            raise ValueError("invalid relative path")
        if any(part in {".", ".."} for part in value.split("/")):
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
