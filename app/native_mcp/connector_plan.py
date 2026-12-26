"""Pure declarative connector validation; no write tool or network execution."""
from typing import Annotated, Literal
from urllib.parse import urlsplit
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from fastapi import HTTPException

from app.connectors.schemas import ConnectorCreate
from app.connectors.router import build_connector_source_for_create

class HttpConnectorDraft(BaseModel):
    """Restricted first authoring profile, separate from full product schema."""
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    name: Annotated[str, Field(min_length=1, max_length=255)]
    base_url: Annotated[str, Field(min_length=1, max_length=2048)]
    connector_type: Literal["generic_http"] = "generic_http"
    source_type: Literal["HTTP_API_POLLING"] = "HTTP_API_POLLING"
    auth_type: Literal["no_auth"] = "no_auth"

    @field_validator("name")
    @classmethod
    def nonempty_name(cls, value):
        if not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("invalid connector name")
        return value.strip()

    @field_validator("base_url")
    @classmethod
    def explicit_origin(cls, value):
        if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value) or "\\" in value:
            raise ValueError("invalid base URL")
        parts = urlsplit(value)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or parts.password is not None
                or "?" in value or "#" in value or "%" in parts.netloc):
            raise ValueError("explicit HTTP(S) base URL without credentials, query or fragment required")
        _ = parts.port
        return value


class ConnectorPlanResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    valid: bool
    code: Literal["VALID_DRAFT", "INVALID_DRAFT", "PRODUCT_VALIDATION_FAILED"]
    connector_type: Literal["generic_http"] = "generic_http"
    source_type: Literal["HTTP_API_POLLING"] = "HTTP_API_POLLING"
    auth_type: Literal["no_auth"] = "no_auth"
    persisted: Literal[False] = False
    network_tested: Literal[False] = False
    executable: Literal[False] = False


def validate_http_connector_draft(raw: dict) -> ConnectorPlanResult:
    """Validate only. Never echo input, exception content, URL or configuration."""
    try:
        draft = HttpConnectorDraft.model_validate(raw)
    except (ValidationError, ValueError):
        return ConnectorPlanResult(valid=False, code="INVALID_DRAFT")
    try:
        payload = ConnectorCreate(**draft.model_dump(), status="STOPPED",
                                  verify_ssl=True, auth_health_check_interval="disabled")
        source = build_connector_source_for_create(payload, 0)
        if source.source_type != draft.source_type or source.auth_json != {"auth_type":"no_auth"}:
            return ConnectorPlanResult(valid=False, code="PRODUCT_VALIDATION_FAILED")
    except (ValidationError, HTTPException, ValueError):
        return ConnectorPlanResult(valid=False, code="PRODUCT_VALIDATION_FAILED")
    return ConnectorPlanResult(valid=True, code="VALID_DRAFT")
