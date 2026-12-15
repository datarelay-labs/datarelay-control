"""Client-side optional Reach/Control/Link workflow.

External documentation and connectivity observations are untrusted input.
No remote MCP client, cross-product credential forwarding or egress grant.
"""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.connectors.source_reference import valid_discovery_path
from app.native_mcp.connector_plan import HttpConnectorDraft, ConnectorPlanResult, validate_http_connector_draft


class HttpOnboardingCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    connector: HttpConnectorDraft
    endpoint: Annotated[str, Field(min_length=1, max_length=512)]
    method: Literal["GET"] = "GET"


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
    return HttpOnboardingPlan(
        connector_validation=result, relative_endpoint_valid=endpoint_ok,
        code="REVIEW_CANDIDATE" if result.valid and endpoint_ok else "CORRECT_CANDIDATE",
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
