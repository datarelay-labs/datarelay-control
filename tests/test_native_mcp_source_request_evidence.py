"""Synthetic static request evidence: no network or credentials."""
import pytest

from app.connectors.source_reference import HttpSourceSnapshot
from app.native_mcp.source_request_evidence import compare_static_source_request
from app.runtime.schemas import HttpApiTestResponse


def sample(**changes):
    meta = dict(method="GET", url="https://fixture.invalid/events",
                endpoint="/events", timeout_seconds=7)
    meta.update(changes)
    return HttpApiTestResponse(ok=True,
        request={"method":"GET","url":"https://fixture.invalid/events"},
        actual_request_sent=meta)


def source(**changes):
    cfg = {"base_url":"https://fixture.invalid","timeout_seconds":7,
           "common_headers":{"X-Example":"fixture-only"}}
    cfg.update(changes)
    return HttpSourceSnapshot(cfg, {"auth_type":"no_auth"})


CFG = {"method":"GET","endpoint":"/events","pagination":{"type":"none"}}


def test_static_request_matches_at_saved_checkpoint_without_revealing_content():
    result = compare_static_source_request(source(), CFG, {"cursor":"private-fixture"}, sample())
    assert result.static_plan_matched and result.checkpoint_independent_request
    assert result.sample_request_metadata_matched
    assert "fixture" not in repr(result)


@pytest.mark.parametrize("change", [{"url":"https://fixture.invalid/other"},
    {"timeout_seconds":8}, {"query_params":{"offset":1}}, {"method":"POST"}])
def test_actual_metadata_drift_remains_unverified(change):
    result = compare_static_source_request(source(), CFG, {}, sample(**change))
    assert result.static_plan_matched and result.checkpoint_independent_request
    assert not result.sample_request_metadata_matched


def test_missing_metadata_not_promoted_to_actual_evidence():
    response = sample().model_copy(update={"actual_request_sent":None})
    result = compare_static_source_request(source(), CFG, None, response)
    assert result.static_plan_matched and not result.sample_request_metadata_matched


@pytest.mark.parametrize("saved", [
    source(headers={"X-Cursor":"{{checkpoint.cursor}}"}),
    source(http_proxy="http://fixture.invalid"),
    source(verify_ssl=False),
    HttpSourceSnapshot({"base_url":"https://fixture.invalid"},{"auth_type":"bearer"}),
    source(extra_option=True),
])
def test_unsupported_source_profile_does_not_claim_parity(saved):
    result = compare_static_source_request(saved, CFG, {"cursor":"0"}, sample())
    assert not result.static_plan_matched
    assert not result.checkpoint_independent_request
    assert not result.sample_request_metadata_matched


def test_incremental_stream_not_static():
    result = compare_static_source_request(source(),
        {**CFG,"incremental_fetch":{"strategy":"cursor"}}, {}, sample())
    assert not result.static_plan_matched
