"""Read-only static HTTP request comparison, never a source probe or permission."""
from dataclasses import dataclass
import math

from app.http.saved_credential import require_saved_resource_auth, require_resource_headers
from app.connectors.source_reference import HttpSourceSnapshot
from app.http.shared_request_builder import (
    build_shared_http_request, merge_saved_http_source_config,
    resolve_http_request_timeout,
)
from app.runtime.preview_service import _flatten_source_row

# Static resource request: only saved, non-refreshing authentication; no proxy.
_SOURCE_KEYS = frozenset({
    "base_url", "headers", "common_headers", "verify_ssl", "http_proxy",
    "timeout", "timeout_seconds", "retry_count", "connector_type", "operational",
})
_STREAM_KEYS = frozenset({
    "method", "endpoint", "event_array_path", "event_root_path",
    "pagination", "union_schema",
})


@dataclass(frozen=True)
class SourceRequestEvidence:
    static_plan_matched: bool = False
    checkpoint_independent_request: bool = False
    sample_request_metadata_matched: bool = False
    reason: str = "SOURCE_REQUEST_PROFILE_REVIEW_REQUIRED"


def compare_static_source_request(source: HttpSourceSnapshot, config: dict,
                                  checkpoint: dict | None, sample) -> SourceRequestEvidence:
    """Compare existing product builders, retaining only booleans and fixed reasons.

    This proves neither actual runtime fetch nor vendor sync-position correctness.
    Masked sample metadata is deliberately not treated as full header/auth proof.
    """
    try:
        if (set(source.config_json) - _SOURCE_KEYS
                or set(config) - _STREAM_KEYS
                or config.get("method") != "GET"
                or config.get("pagination", {"type": "none"}) != {"type": "none"}):
            return SourceRequestEvidence()
        # Product-created HTTP Sources include connector metadata. Accept only
        # the known generic HTTP type and the inactive health-check profile;
        # neither participates in the static resource request.
        operational = source.config_json.get("operational", {})
        if (source.config_json.get("connector_type", "generic_http") != "generic_http"
                or not isinstance(operational, dict)
                or set(operational) - {"auth_health_check_interval", "auth_test_path",
                                       "last_auth_check_at", "last_auth_check_status",
                                       "last_auth_error"}
                or operational.get("auth_health_check_interval", "disabled") != "disabled"):
            return SourceRequestEvidence()
        runtime = merge_saved_http_source_config(source.config_json, source.auth_json)
        preview = _flatten_source_row(source)
        auth = require_saved_resource_auth(runtime,exact_auth=source.auth_json)
        preview_auth = require_saved_resource_auth(preview,exact_auth=source.auth_json)
        if (auth != preview_auth or runtime.get("http_proxy")
                or runtime.get("verify_ssl", True) is not True):
            return SourceRequestEvidence()
        # Static profile excludes templates even if this particular cursor happens
        # to render to the same value as a neutral preview.
        headers = runtime.get("headers")
        if headers is None:
            headers = runtime.get("common_headers") or {}
        if (not isinstance(headers, dict)
                or not isinstance(runtime.get("base_url"), str)
                or any(not isinstance(k, str) or not isinstance(v, str)
                       or "{" in k or "{" in v or "}" in k or "}" in v
                       for k, v in headers.items())
                or any(c in runtime["base_url"] for c in "{}")
                or not isinstance(config.get("endpoint"), str)
                or any(c in config["endpoint"] for c in "{}")):
            return SourceRequestEvidence()
        probe_config = {"method": "GET", "endpoint": config["endpoint"]}
        planned = build_shared_http_request(source_config=preview,
            stream_config=probe_config, mode="api_test")
        current = build_shared_http_request(source_config=runtime,
            stream_config=config, mode="runtime", checkpoint_value=checkpoint)
        require_resource_headers(current.connector_headers,current.stream_headers,auth)
        baseline = build_shared_http_request(source_config=runtime,
            stream_config=config, mode="runtime", checkpoint_value=None)
        timeout = resolve_http_request_timeout(runtime, config)
        if (planned != current or not math.isfinite(timeout) or timeout <= 0
                or timeout != resolve_http_request_timeout(preview, probe_config)):
            return SourceRequestEvidence(reason="SOURCE_REQUEST_PLAN_MISMATCH")
        if baseline != current:
            return SourceRequestEvidence(static_plan_matched=True,
                                         reason="SOURCE_REQUEST_POSITION_DEPENDENT")
        meta = sample.actual_request_sent
        matched = bool(sample.ok and meta is not None and meta.method == current.method
                       and meta.url == current.url and meta.endpoint == config["endpoint"]
                       and meta.query_params == current.params
                       and meta.json_body_masked is None and meta.timeout_seconds == timeout)
        return SourceRequestEvidence(True, True, matched,
            "STATIC_REQUEST_METADATA_MATCHED" if matched else "SAMPLE_REQUEST_METADATA_UNVERIFIED")
    except Exception:
        return SourceRequestEvidence(reason="SOURCE_REQUEST_PLAN_UNVERIFIED")
