"""Client-side optional Reach/Control/Link workflow.

External documentation and connectivity observations are untrusted input.
The client transfers only typed request/observation metadata. No remote MCP
client, credential forwarding or egress grant.
"""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from urllib.parse import urlsplit
from app.http.shared_request_builder import build_shared_http_request

from app.connectors.source_reference import valid_discovery_path
from app.native_mcp.connector_plan import HttpConnectorDraft, ConnectorPlanResult, validate_http_connector_draft


def _public_reference_url(value):
    # Metadata only. Never resolve, navigate, or authorize this input.
    if (not value.isascii() or any(c.isspace() or ord(c)<32 or ord(c)==127 for c in value)
            or any(c in value for c in ("\\","?","#"))):
        raise ValueError("explicit HTTP reference required")
    parts=urlsplit(value)
    if (parts.scheme not in {"http","https"} or not parts.hostname or parts.username is not None
            or parts.password is not None or "%" in parts.netloc):
        raise ValueError("explicit HTTP reference required")
    _=parts.port
    return value


ReferenceURL = Annotated[str,Field(min_length=1,max_length=2048)]


class ReachDocumentationHint(BaseModel):
    """Client-transferred request facts, not browser or vendor attestation."""
    model_config = ConfigDict(extra="forbid",strict=True,frozen=True,hide_input_in_errors=True)
    document_url: ReferenceURL
    request_url: ReferenceURL
    method: Literal["GET"] = "GET"
    auth_type: Literal["no_auth"] = "no_auth"

    _url=field_validator("document_url","request_url")(_public_reference_url)


class LinkConnectivityHint(BaseModel):
    """Untrusted result metadata from an independently authorized host call."""
    model_config = ConfigDict(extra="forbid",strict=True,frozen=True,hide_input_in_errors=True)
    target_url: ReferenceURL
    managed_host: Annotated[str,Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
    http_status: Annotated[int,Field(ge=100,le=599)] | None = None
    records: Annotated[int,Field(ge=0,le=1000000)] | None = None
    response_sha256: Annotated[str,Field(pattern=r"^[a-f0-9]{64}$")] | None = None

    _url=field_validator("target_url")(_public_reference_url)


class HttpOnboardingCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    connector: HttpConnectorDraft
    endpoint: Annotated[str, Field(min_length=1, max_length=512)]
    method: Literal["GET"] = "GET"
    documentation: ReachDocumentationHint | None = None
    connectivity: LinkConnectivityHint | None = None


class HandoffStep(BaseModel):
    product: Literal["Reach", "Control", "Link"]
    purpose: str
    optional: bool
    required_evidence: str


class HttpOnboardingPlan(BaseModel):
    connector_validation: ConnectorPlanResult
    relative_endpoint_valid: bool
    code: Literal["REVIEW_CANDIDATE", "CORRECT_CANDIDATE"]
    steps: tuple[HandoffStep, ...]
    documentation_hint: Literal["NOT_PROVIDED","TARGET_MATCH","TARGET_MISMATCH","INVALID_CANDIDATE"] = "NOT_PROVIDED"
    connectivity_hint: Literal["NOT_PROVIDED","TARGET_MISMATCH","REPORTED_HTTP_SUCCESS",
        "REPORTED_HTTP_ERROR","REPORTED_NO_RESPONSE","INVALID_CANDIDATE"] = "NOT_PROVIDED"
    # Never accept an external observation as a Control-owned receipt.
    external_evidence_verified: Literal[False] = False
    # Documentation and a Link observation do not establish a delivery or
    # product authorization. Control must perform its own qualified checks.
    reach_required: Literal[False] = False
    link_required: Literal[False] = False
    external_call_performed: Literal[False] = False
    product_approval_verified: Literal[False] = False
    persisted: Literal[False] = False
    network_tested: Literal[False] = False
    deploy_ready: Literal[False] = False


def plan_http_onboarding(candidate: HttpOnboardingCandidate) -> HttpOnboardingPlan:
    if type(candidate) is not HttpOnboardingCandidate:
        raise ValueError("typed onboarding candidate required")
    result = validate_http_connector_draft(candidate.connector.model_dump())
    endpoint_ok = (len(candidate.endpoint) <= 512 and valid_discovery_path(candidate.endpoint))
    target = None
    if result.valid and endpoint_ok:
        # Match the actual product URL construction, including base paths.
        target=build_shared_http_request(source_config={"base_url":candidate.connector.base_url},
            stream_config={"method":candidate.method,"endpoint":candidate.endpoint},mode="runtime").url
    docs="NOT_PROVIDED"
    if candidate.documentation is not None:
        docs=("INVALID_CANDIDATE" if target is None else
              "TARGET_MATCH" if candidate.documentation.request_url==target else "TARGET_MISMATCH")
    link="NOT_PROVIDED"
    if candidate.connectivity is not None:
        hint=candidate.connectivity
        link=("INVALID_CANDIDATE" if target is None else
              "TARGET_MISMATCH" if hint.target_url!=target else
              "REPORTED_NO_RESPONSE" if hint.http_status is None else
              "REPORTED_HTTP_SUCCESS" if 200<=hint.http_status<300 else "REPORTED_HTTP_ERROR")
    return HttpOnboardingPlan(
        connector_validation=result, relative_endpoint_valid=endpoint_ok,
        code="REVIEW_CANDIDATE" if target is not None and docs!="TARGET_MISMATCH" else "CORRECT_CANDIDATE",
        documentation_hint=docs,connectivity_hint=link,
        steps=(
            HandoffStep(product="Reach", purpose="Read authorized vendor documentation; extract supported HTTP request facts.",
                        optional=True, required_evidence="Vendor documentation and explicit authentication/request contract."),
            HandoffStep(product="Control", purpose="Validate candidate, use current saved Source revision and authorized discovery; review topology and effective processing.",
                        optional=False, required_evidence="Product validation, current source sample, exact saved revisions and explicit approval."),
            HandoffStep(product="Link", purpose="When needed, inspect connectivity from the separately authorized managed host using its existing access.",
                        optional=True, required_evidence="Actual authorized observation of relevant source/destination connectivity; no policy modification."),
            HandoffStep(product="Control", purpose="Use native product execution only after readiness and authorization; inspect independent receiver and checkpoint evidence.",
                        optional=False, required_evidence="Current runtime source, receiver, sync-position and approval evidence."),
        ),
    )
