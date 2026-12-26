"""HTTP API polling — fetch raw responses for StreamRunner."""

from __future__ import annotations

import time
from typing import Any

import httpx

from app.http.outbound_httpx_timeout import outbound_httpx_timeout
from app.http.shared_request_builder import (
    build_outbound_debug_detail, build_shared_http_request, resolve_http_request_timeout,
)
from app.http_util.retry_after import parse_retry_after_seconds
from app.pollers.http_query_params import httpx_body_kwargs, merge_url_query_params
from app.connectors.auth import apply_auth_to_http_request, normalize_connector_auth
from app.runtime.dataplane import json_loads
from app.runtime.errors import PreviewRequestError, SourceFetchError
from app.runtime.preview_service import _target_suggests_login_redirect, perform_http_session_login


def _get(data: Any, key: str, default: Any = None) -> Any:
    """Read key from dict/object."""

    if isinstance(data, dict):
        return data.get(key, default)
    return getattr(data, key, default)


class HttpPoller:
    """HTTP poller with retry/backoff and basic 429 handling."""

    def __init__(self, *, approved_probe_route=None, approved_numeric_query=None):
        # Internal single-request qualification only. Ordinary Runtime
        # continues using the established poller transport and retries.
        self._bounded_client = None
        if approved_probe_route is not None:
            from app.http.bounded_probe import BoundedProbeClient
            self._bounded_client = BoundedProbeClient(approved_probe_route, approved_numeric_query=approved_numeric_query)

    def fetch(
        self,
        source_config: dict[str, Any],
        stream_config: dict[str, Any],
        checkpoint: dict[str, Any] | None,
    ) -> Any:
        """Fetch JSON payload for one stream cycle.

        Supports GET/POST, timeout, retry, backoff, and Retry-After for 429.
        """

        plan = build_shared_http_request(
            source_config=dict(source_config or {}),
            stream_config=dict(stream_config or {}),
            mode="runtime",
            checkpoint_value=checkpoint,
        )
        method = plan.method
        url = plan.url

        if not str(_get(source_config, "base_url", "")).strip():
            raise SourceFetchError("HTTP source_config.base_url is required")
        endpoint_raw = str(_get(stream_config, "endpoint", "") or _get(stream_config, "endpoint_path", "")).strip()
        if not endpoint_raw:
            raise SourceFetchError("HTTP stream_config.endpoint is required")
        if method not in {"GET", "POST"}:
            raise SourceFetchError(f"Unsupported HTTP method: {method}")

        timeout_seconds = resolve_http_request_timeout(source_config, stream_config)
        retries = int(_get(stream_config, "retry_count", _get(source_config, "retry_count", 2)))
        initial_backoff = float(_get(stream_config, "retry_backoff_seconds", 1.0))

        verify_ssl = bool(_get(source_config, "verify_ssl", True))
        proxy_url = _get(source_config, "http_proxy") or None
        base_url_raw = str(_get(source_config, "base_url", "")).strip()

        headers = dict(plan.connector_headers)
        params_dict = dict(plan.params)

        auth = normalize_connector_auth(source_config)
        if getattr(self, "_bounded_client", None) is not None:
            # Reuse the actual Runtime request construction. No login,
            # token refresh, proxy, body or retries. A numeric query
            # must exactly match the independent bounded-client approval.
            if (method != "GET" or plan.normalized_json_body is not None
                    or proxy_url is not None or verify_ssl is not True):
                raise SourceFetchError("Bounded runtime source profile rejected")
            try:
                from app.http.saved_credential import require_saved_resource_auth, require_resource_headers
                auth = require_saved_resource_auth(source_config)
                require_resource_headers(headers,plan.stream_headers,auth)
                self._bounded_client._reject_credential_echo = auth["auth_type"]!="NO_AUTH"
                headers, authenticated_params = apply_auth_to_http_request(
                    auth,headers,dict(params_dict),True,None,timeout_seconds,base_url_raw)
                if authenticated_params != params_dict:
                    raise ValueError("credential query override")
                headers.update(plan.stream_headers)
                response = self._bounded_client.request(method, url, headers=headers, params=params_dict,
                                                        follow_redirects=False)
                if not 200 <= response.status_code < 300:
                    raise ValueError("source rejected")
                return json_loads(response.content)
            except Exception:
                raise SourceFetchError("Bounded runtime source probe failed") from None

        try:
            headers, params_dict = apply_auth_to_http_request(
                auth,
                headers,
                params_dict,
                verify_ssl,
                proxy_url if isinstance(proxy_url, str) else None,
                timeout_seconds,
                base_url_raw,
            )
        except PreviewRequestError as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            raise SourceFetchError(str(detail.get("message") or detail)) from exc

        headers.update(plan.stream_headers)
        if auth.get("auth_type") == "SESSION_LOGIN":
            headers = {str(k): str(v) for k, v in headers.items() if str(k).lower() != "cookie"}

        params = merge_url_query_params(url, params_dict)

        rendered_body = plan.normalized_json_body
        body_kwargs = httpx_body_kwargs(rendered_body, headers)

        attempts = retries + 1
        last_error: Exception | None = None
        session_login = auth.get("auth_type") == "SESSION_LOGIN"

        def send(cli: httpx.Client) -> httpx.Response:
            req_kw: dict[str, Any] = {
                "method": method,
                "url": url,
                "headers": headers,
                "params": params,
                "follow_redirects": False,
            }
            req_kw.update(body_kwargs)
            return cli.request(**req_kw)

        def ensure_session_login(cli: httpx.Client) -> None:
            if not session_login:
                return
            try:
                perform_http_session_login(cli, source_config)
            except PreviewRequestError as exc:
                detail = exc.detail if isinstance(exc.detail, dict) else {}
                raise SourceFetchError(str(detail.get("message") or detail)) from exc

        httpx_timeout = outbound_httpx_timeout(timeout_seconds)
        with httpx.Client(
            verify=verify_ssl,
            proxy=proxy_url if isinstance(proxy_url, str) else None,
            timeout=httpx_timeout,
        ) as client:
            ensure_session_login(client)
            for attempt in range(1, attempts + 1):
                try:
                    response = send(client)
                    if session_login and (
                        response.status_code == 401
                        or (
                            response.status_code in (301, 302, 303, 307, 308)
                            and _target_suggests_login_redirect(response)
                        )
                    ):
                        ensure_session_login(client)
                        response = send(client)

                    if response.status_code == 429:
                        retry_after = response.headers.get("Retry-After")
                        sleep_seconds = parse_retry_after_seconds(
                            retry_after,
                            fallback_seconds=initial_backoff * (2 ** (attempt - 1)),
                        )
                        if attempt < attempts:
                            time.sleep(max(sleep_seconds, 0))
                            continue
                        raise SourceFetchError("HTTP 429 exceeded retries")

                    if response.status_code >= 400:
                        detail = build_outbound_debug_detail(response=response, body_kwargs=body_kwargs)
                        raise SourceFetchError(
                            f"HTTP {response.status_code} for {method} {response.request.url}",
                            detail=detail,
                        )

                    try:
                        # ``response.json()`` semantics (``json.loads(response.content)``) in Rust.
                        return json_loads(response.content)
                    except ValueError as exc:
                        raise SourceFetchError("HTTP response is not valid JSON") from exc

                except SourceFetchError as exc:
                    if exc.detail.get("response_status") is not None:
                        raise
                    last_error = exc
                    if attempt >= attempts:
                        break
                    time.sleep(max(initial_backoff * (2 ** (attempt - 1)), 0))
                except httpx.HTTPError as exc:
                    last_error = exc
                    if attempt >= attempts:
                        break
                    time.sleep(max(initial_backoff * (2 ** (attempt - 1)), 0))

        raise SourceFetchError(f"HTTP polling failed after retries: {_failed_target(last_error)}{last_error}")


def _failed_target(error: Exception | None) -> str:
    """``host:port: `` of a request that got no answer; path and query may hold secrets."""

    try:
        url = error.request.url if isinstance(error, httpx.HTTPError) else None
    except RuntimeError:  # httpx: the error has no request
        return ""
    if url is None:
        return ""
    return f"{url.host}:{url.port or (443 if url.scheme == 'https' else 80)}: "


class HTTPPoller(HttpPoller):
    """Backward-compatible class name alias."""


# Historical names (tests may monkeypatch these module attributes).
_apply_auth_to_request = apply_auth_to_http_request
_normalize_auth = normalize_connector_auth
