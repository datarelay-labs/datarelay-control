"""Shared saved HTTP Source revision snapshot for product preview services."""
from dataclasses import dataclass
import re
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.config_concurrency import as_utc
from app.connectors.models import Connector
from app.sources.models import Source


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


def _read_reference_row(db, connector_id: int, *, include_configuration: bool):
    """Read a single statement snapshot after the caller checks product authority.

    REST connector and preview services differ in their primary-source
    selection for multi-source connectors. Until an explicit Source binding
    is supported end to end, reject ambiguity rather than use another Source.
    """
    if type(connector_id) is not int or not 1 <= connector_id <= 2147483647:
        raise ConnectorReferenceRejected()
    c, s = Connector.__table__, Source.__table__
    columns = [c.c.id.label("connector_id"), s.c.id.label("source_id"),
               c.c.updated_at.label("connector_updated_at"),
               s.c.updated_at.label("source_updated_at"), s.c.source_type]
    if include_configuration:
        columns.extend((s.c.config_json, s.c.auth_json))
    with db.no_autoflush:
        rows = db.execute(
            select(*columns).select_from(c.join(s, s.c.connector_id == c.c.id))
            .where(c.c.id == connector_id).order_by(s.c.id).limit(2)
        ).mappings().all()
    if len(rows) != 1 or rows[0]["source_type"] != "HTTP_API_POLLING":
        raise ConnectorReferenceRejected()
    row = dict(rows[0])
    if row["connector_updated_at"] is None or row["source_updated_at"] is None:
        raise ConnectorReferenceRejected()
    row["connector_updated_at"] = as_utc(row["connector_updated_at"])
    row["source_updated_at"] = as_utc(row["source_updated_at"])
    configuration = (row.pop("config_json"), row.pop("auth_json")) if include_configuration else None
    return SavedHttpConnectorReference.model_validate(row), configuration


def read_saved_http_reference(db, connector_id: int) -> SavedHttpConnectorReference:
    reference, _ = _read_reference_row(db, connector_id, include_configuration=False)
    return reference


def require_current_http_reference(db, reference: SavedHttpConnectorReference) -> None:
    """Recheck both revisions and the owned Source; no authorization implied."""
    if type(reference) is not SavedHttpConnectorReference:
        raise ConnectorReferenceRejected()
    if read_saved_http_reference(db, reference.connector_id) != reference:
        raise ConnectorReferenceRejected()


@dataclass(frozen=True, repr=False)
class HttpSourceSnapshot:
    """Internal preview-service input; never serialize or expose to MCP."""
    config_json: dict
    auth_json: dict


def load_current_http_source_snapshot(db, reference: SavedHttpConnectorReference) -> HttpSourceSnapshot:
    """Load config and exact revisions in the same query, without fallback.

    This is only a configuration snapshot, not authorization to run a probe.
    Existing product preview code owns flattening/authentication.
    """
    if type(reference) is not SavedHttpConnectorReference:
        raise ConnectorReferenceRejected()
    actual, configuration = _read_reference_row(
        db, reference.connector_id, include_configuration=True)
    if actual != reference or configuration is None:
        raise ConnectorReferenceRejected()
    config, auth = configuration
    if not isinstance(config, dict) or not isinstance(auth, dict):
        raise ConnectorReferenceRejected()
    return HttpSourceSnapshot(config, auth)


def valid_discovery_path(value: object) -> bool:
    """Shared first-slice relative path grammar for bound discovery only."""
    if type(value) is not str or not 1 <= len(value) <= 512:
        return False
    if value == "/":
        return True
    return bool(re.fullmatch(r"/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*/?", value)
                and not any(part in {".", ".."} for part in value.split("/")))
