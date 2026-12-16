"""Bounded projections over existing product analysis; no network or persistence."""
import json

import pytest

from app.native_mcp.discovery_analysis import (
    DiscoveryAnalysisRejected, RecordSelection, analyze_selection, discover_candidates,
)
from app.runtime.schemas import HttpApiTestResponse, HttpApiTestAnalysis
from app.runtime.response_analysis import build_http_api_test_analysis_dict


def response(payload, **changes):
    raw = json.dumps(payload)
    # A product API test response, including deliberately sensitive fixture
    # values in metadata and sample values. Never emit those in the projection.
    analysis = build_http_api_test_analysis_dict(payload, raw_body=raw,
                                               content_type="application/json")
    result = HttpApiTestResponse(
        ok=True, request={"method": "GET", "url": "https://fixture.invalid/private"},
        response={"status_code": 200, "latency_ms": 1, "raw_body": raw,
                  "headers": {"x-fixture": "fixture-secret"}, "parsed_json": payload},
        analysis=HttpApiTestAnalysis.model_validate(analysis))
    return result.model_copy(update=changes)


def select(path="$.data.events", root="$.event"):
    return RecordSelection(event_array_path=path, event_root_path=root)


def fixture(count=20):
    return {"next_cursor": "fixture-secret", "offset": 10, "data": {"events": [
        {"event": {"id": str(i), "timestamp": "2026-12-15T01:00:00Z",
                   "common": "fixture-secret", **({"rare": True} if i == 0 else {})}}
        for i in range(count)]}}


def test_candidates_do_not_automatically_select_or_echo_values():
    result = discover_candidates(response(fixture()))
    assert result.selection_required and not result.persisted
    assert [(x.path, x.count) for x in result.record_paths] == [("$.data.events", 20)]
    assert {x.checkpoint_type for x in result.pagination_candidates} == {"CURSOR", "OFFSET"}
    assert all(x.scope == "response" for x in result.pagination_candidates)
    assert "fixture-secret" not in result.model_dump_json()
    assert "fixture.invalid" not in result.model_dump_json()


def test_explicit_selection_uses_runtime_and_accurate_union_counts():
    result = analyze_selection(response(fixture()), select())
    assert result.total_events == result.available_records == 20
    assert result.sample_target_met and not result.sample_capped
    assert result.field_counts_complete
    fields = {x.field_path: x for x in result.fields}
    assert fields["$.id"].occurrence_count == 20
    assert fields["$.rare"].occurrence_count == 1 and fields["$.rare"].rare
    assert fields["$.common"].field_type == "string"
    assert not result.persisted and not result.checkpoint_advanced and not result.delivery_performed
    assert "fixture-secret" not in result.model_dump_json()
    kinds = {(x.scope, x.checkpoint_type, x.field_path) for x in result.checkpoint_candidates}
    assert ("response", "CURSOR", "$.next_cursor") in kinds
    assert ("event", "EVENT_ID", "$.id") in kinds
    assert ("event", "TIMESTAMP", "$.timestamp") in kinds


@pytest.mark.parametrize("count,expected,target,capped", [(1,1,False,False),(9,9,False,False),
                                                          (10,10,True,False),(25,20,True,True)])
def test_sample_size_truthful(count, expected, target, capped):
    result = analyze_selection(response(fixture(count)), select())
    assert (result.available_records, result.total_events, result.sample_target_met, result.sample_capped) == (
        count, expected, target, capped)


def test_root_array_and_same_named_envelope_event_field():
    result = analyze_selection(response([{"id": "a"}, {"id": "b"}]), select("$", "$"))
    assert result.total_events == 2
    assert result.fields[0].field_path == "$.id"
    result = analyze_selection(response({"id": "envelope", "items": [{"id": "event"}]}),
                               select("$.items", "$"))
    assert {(c.scope,c.field_path) for c in result.checkpoint_candidates} == {
        ("response","$.id"),("event","$.id")}


@pytest.mark.parametrize("selection", [select("$.other"),select("$.data.events[0]"),
    select("$.data.events", "$.missing"),select("$.data.events", "$.event.id"),
    select("$.data.events", "$.*"),select("$.data.events", "$['event']")])
def test_selection_never_falls_back(selection):
    with pytest.raises(DiscoveryAnalysisRejected):
        analyze_selection(response(fixture()), selection)


def test_mixed_records_rejected_and_missing_nested_event_rejected():
    data = fixture()
    data["data"]["events"].append("not an event")
    assert not discover_candidates(response(data)).record_paths
    with pytest.raises(DiscoveryAnalysisRejected):
        analyze_selection(response(data), select())
    data = fixture()
    data["data"]["events"][1] = {"wrong": {}}
    with pytest.raises(DiscoveryAnalysisRejected):
        analyze_selection(response(data), select())


@pytest.mark.parametrize("payload", [{"a": "x"*140000}, {"a": list(range(5000))},
                                    {"a": "x"*40000+"😀"*30000},
                                    {"a": {str(i):i for i in range(4100)}}])
def test_payload_budget(payload):
    with pytest.raises(DiscoveryAnalysisRejected):
        discover_candidates(response(payload))


def test_nonfinite_and_depth_rejected_before_product_analysis():
    base = response(fixture())
    deep = {}
    for _ in range(15):
        deep = {"a":deep}
    for payload in ({"a": float("nan")}, deep):
        with pytest.raises(DiscoveryAnalysisRejected):
            discover_candidates(base.model_copy(update={"response": base.response.model_copy(
                update={"parsed_json": payload})}))


def test_failed_incomplete_or_nonjson_response_rejected():
    base = response(fixture())
    for result in (base.model_copy(update={"ok":False}), base.model_copy(update={"analysis":None}),
        base.model_copy(update={"response":None}), base.model_copy(update={"response":base.response.model_copy(
            update={"status_code":302})}), base.model_copy(update={"analysis":base.analysis.model_copy(
            update={"response_summary":base.analysis.response_summary.model_copy(update={"truncation":"response_truncated"})})})):
        with pytest.raises(DiscoveryAnalysisRejected):
            discover_candidates(result)


def test_nested_array_occurrences_and_sample_limit_warning():
    payload = {"items":[{"tags":[{"a":1},{"a":2},{"a":3},{"a":4}]},{"tags":[{"a":5}]}]}
    result = analyze_selection(response(payload), select("$.items","$"))
    fields = {f.field_path:f for f in result.fields}
    assert fields["$.tags[].a"].occurrence_count == 2
    assert not result.field_counts_complete


def test_literal_dotted_key_is_not_treated_as_nested_record_path():
    payload = {"data.events":[{"id":1}]}
    result = discover_candidates(response(payload))
    assert not result.record_paths and result.truncated


def test_colliding_literal_and_nested_path_is_ambiguous():
    payload = {"data.events": [{"id": 1}], "data": {"events": [{"id": 2}]}}
    result = discover_candidates(response(payload))
    assert not result.record_paths and result.truncated
    with pytest.raises(DiscoveryAnalysisRejected):
        analyze_selection(response(payload), select("$.data.events", "$"))


def test_checkpoint_collision_and_boolean_not_promoted():
    payload = {"meta.cursor": "a", "meta": {"cursor": "b"}, "offset": True,
               "items": [{"id": True}, {"id": "real-id", "next_cursor": "abc"}]}
    result = discover_candidates(response(payload))
    assert not result.pagination_candidates
    selected = analyze_selection(response(payload), select("$.items", "$"))
    assert {(c.scope, c.field_path) for c in selected.checkpoint_candidates} == {
        ("event", "$.id"), ("event", "$.next_cursor")}


def test_incomplete_field_counts_do_not_assign_rare_flag():
    payload = {"items": [{"arr": [{"x": 1} for _ in range(4)]}]}
    result = analyze_selection(response(payload), select("$.items", "$"))
    assert not result.field_counts_complete and result.field_count_warnings
    assert all(field.rare is None for field in result.fields)


def test_actual_product_preview_to_discovery_projection(monkeypatch):
    import httpx
    from app.runtime.preview_service import run_http_api_test
    from app.runtime.schemas import HttpApiTestRequest

    class FixtureClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def request(self, method, url, **kwargs):
            return httpx.Response(200, request=httpx.Request(method, url), json=fixture())

    monkeypatch.setattr("app.connectors.auth_execute.httpx.Client",
                        lambda *args, **kwargs: FixtureClient())
    result = run_http_api_test(HttpApiTestRequest(
        source_config={"base_url": "https://fixture.invalid", "auth_type": "no_auth"},
        stream_config={"method": "GET", "endpoint": "/events"}, fetch_sample=True))
    candidates = discover_candidates(result)
    assert candidates.record_paths[0].path == "$.data.events"
    selected = analyze_selection(result, select())
    assert selected.total_events == 20
    assert "fixture-secret" not in candidates.model_dump_json() + selected.model_dump_json()
