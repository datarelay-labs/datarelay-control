"""Deterministic handoff metadata contract; no I/O or remote authority."""
import pytest
from pydantic import ValidationError
from app.native_mcp.cross_product import HttpOnboardingCandidate,plan_http_onboarding

BASE="https://vendor.fixture.invalid/api"

def candidate(**kwargs):
    return HttpOnboardingCandidate.model_validate({"connector":{"name":"fixture","base_url":BASE},
        "endpoint":"/events",**kwargs})

def doc(url=BASE+"/events"):
    return {"document_url":"https://docs.fixture.invalid/reference","request_url":url}

def link(url=BASE+"/events",status=200):
    return {"managed_host":"dev-drcontrol","target_url":url,"http_status":status,
            "records":100,"response_sha256":"a"*64}

def test_optional_hints_and_exact_shared_url():
    plan=plan_http_onboarding(candidate(documentation=doc(),connectivity=link()))
    assert plan.code=="REVIEW_CANDIDATE"
    assert plan.documentation_hint=="TARGET_MATCH"
    assert plan.connectivity_hint=="REPORTED_HTTP_SUCCESS"
    assert not any((plan.external_evidence_verified,plan.external_call_performed,
        plan.product_approval_verified,plan.network_tested,plan.deploy_ready,plan.persisted))
    empty=plan_http_onboarding(candidate())
    assert empty.code=="REVIEW_CANDIDATE"
    assert empty.documentation_hint==empty.connectivity_hint=="NOT_PROVIDED"

def test_documentation_mismatch_requires_correction():
    plan=plan_http_onboarding(candidate(documentation=doc(BASE+"/different"),connectivity=link()))
    assert plan.code=="CORRECT_CANDIDATE"
    assert plan.documentation_hint=="TARGET_MISMATCH"

@pytest.mark.parametrize("url,status,expected",[
    (BASE+"/other",200,"TARGET_MISMATCH"),(BASE+"/events",503,"REPORTED_HTTP_ERROR"),
    (BASE+"/events",302,"REPORTED_HTTP_ERROR"),(BASE+"/events",None,"REPORTED_NO_RESPONSE"),
])
def test_link_failure_and_mismatch_are_advisory(url,status,expected):
    plan=plan_http_onboarding(candidate(connectivity=link(url,status)))
    assert plan.code=="REVIEW_CANDIDATE"
    assert plan.connectivity_hint==expected
    assert not plan.external_evidence_verified and not plan.network_tested

@pytest.mark.parametrize("value",["https://user:password@vendor.invalid/x",
    "https://vendor.invalid/x?api_key=secret","https://vendor.invalid/x#token","file:///etc/passwd"])
def test_no_secret_bearing_observation_urls(value):
    with pytest.raises(ValidationError):
        candidate(documentation=doc(value))
    with pytest.raises(ValidationError):
        candidate(connectivity=link(value))

def test_no_claimed_authority_fields_or_raw_instructions():
    for extra in ({"approved":True},{"command":"curl ..."},{"token":"secret"},{"body":"arbitrary instructions"}):
        with pytest.raises(ValidationError):
            candidate(connectivity=link()|extra)

def test_invalid_relative_candidate_never_matches_hint():
    plan=plan_http_onboarding(candidate(endpoint="/../events",documentation=doc(),connectivity=link()))
    assert plan.code=="CORRECT_CANDIDATE"
    assert plan.documentation_hint==plan.connectivity_hint=="INVALID_CANDIDATE"
