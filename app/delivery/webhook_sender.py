"""Webhook POST delivery."""

from __future__ import annotations

import time
from typing import Any

import httpx

from app.http.outbound_httpx_timeout import outbound_httpx_timeout
from app.delivery.connection_pool import get_httpx_client, invalidate_httpx_client
from app.delivery.webhook_payload_mode import (
    WEBHOOK_PAYLOAD_MODE_BATCH,
    WEBHOOK_PAYLOAD_MODE_SINGLE,
    resolve_webhook_payload_mode,
)
from app.formatters.config_resolver import resolve_formatter_config
from app.formatters.json_formatter import format_webhook_events
from app.formatters.message_prefix import (
    MessagePrefixResolveContext,
    effective_message_prefix_enabled,
    effective_message_prefix_template,
)
from app.runtime.dataplane import json_dumps_bytes, webhook_prefixed_body
from app.runtime.errors import DestinationSendError, is_retryable_http_status


def _json_post_kwargs(headers: dict[str, Any], body: Any) -> dict[str, Any]:
    """Request kwargs equivalent to ``client.post(url, headers=headers, json=body)``.

    The body is encoded by the Rust data plane with httpx's JSON settings
    (``ensure_ascii=False``, compact separators, ``allow_nan=False``, UTF-8), and
    the ``Content-Length`` / ``Content-Type: application/json`` defaults httpx
    would add are applied the same way (only when absent, case-insensitively,
    after the caller's headers), so the request bytes are unchanged.
    """

    content = json_dumps_bytes(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    post_headers = dict(headers)
    present = {str(key).lower() for key in post_headers}
    for key, value in (("Content-Length", str(len(content))), ("Content-Type", "application/json")):
        if key.lower() not in present:
            post_headers[key] = value
    return {"headers": post_headers, "content": content}


def _http_status_text(exc: httpx.HTTPStatusError) -> str:
    """HTTPX appends a link to its own help page; the operator needs only the answer itself."""

    return str(exc).split("\nFor more information", 1)[0]


class WebhookSender:
    """Post event batches to webhook destinations with retry/backoff."""

    def send(
        self,
        events: list[dict[str, Any]],
        config: dict[str, Any],
        formatter_override: dict[str, Any] | None = None,
        *,
        prefix_context: MessagePrefixResolveContext | None = None,
        idempotency_key: str | None = None,
    ) -> None:
        """Send events to webhook endpoint.

        Config supports: url, headers, timeout_seconds, retry_count, retry_backoff_seconds, batch_size.
        formatter_override: Route-level formatter when non-empty (same resolution as syslog).
        idempotency_key: optional Idempotency-Key header for sinks that support dedupe.
        """

        # StreamRunner skips calling send when extract_events returns []; keep guard for callers/tests.
        if not events:
            return

        try:
            resolve_formatter_config(config, formatter_override)
        except ValueError as exc:
            raise DestinationSendError(str(exc)) from exc

        url = str(config.get("url", "")).strip()
        if not url:
            raise DestinationSendError("Webhook destination requires url")

        headers = dict(config.get("headers", {}))
        if idempotency_key:
            headers = {**headers, "Idempotency-Key": str(idempotency_key)}
        timeout_seconds = float(config.get("timeout_seconds", 10))
        retries = int(config.get("retry_count", 2))
        backoff = float(config.get("retry_backoff_seconds", 1.0))
        batch_size = max(1, int(config.get("batch_size", len(events) or 1)))
        payload_mode = resolve_webhook_payload_mode(config)

        route_fc = dict(formatter_override or {})
        prefix_on = effective_message_prefix_enabled(route_fc, "WEBHOOK_POST")
        prefix_template = effective_message_prefix_template(route_fc)

        if prefix_on:
            batches = [
                events[i : i + batch_size] for i in range(0, len(events), batch_size)
            ]
        elif payload_mode == WEBHOOK_PAYLOAD_MODE_SINGLE:
            batches = [[e] for e in events]
        else:
            batches = [
                events[i : i + batch_size] for i in range(0, len(events), batch_size)
            ]

        httpx_timeout = outbound_httpx_timeout(timeout_seconds)
        pool_key = f"webhook:{url}"
        client = get_httpx_client(pool_key=pool_key, timeout=httpx_timeout)
        # Leading events confirmed by the receiver; lets the runner resume a Route mid-batch.
        delivered_event_count = 0
        try:
            for batch_index, batch in enumerate(batches):
                if prefix_on:
                    post_headers = {**headers, "Content-Type": "text/plain; charset=utf-8"}
                    post_kwargs: dict = {
                        "headers": post_headers,
                        "content": webhook_prefixed_body(batch, prefix_template, prefix_context),
                    }
                elif payload_mode == WEBHOOK_PAYLOAD_MODE_SINGLE:
                    assert len(batch) == 1
                    post_kwargs = _json_post_kwargs(headers, dict(batch[0]))
                else:
                    post_kwargs = _json_post_kwargs(headers, format_webhook_events(batch))
                # A logical send may contain multiple HTTP requests. Reuse the
                # request key on retry, but never let distinct batches share it.
                if idempotency_key and len(batches) > 1:
                    post_kwargs["headers"] = {
                        **post_kwargs["headers"],
                        "Idempotency-Key": f"{idempotency_key}-batch-{batch_index}",
                    }
                attempts = retries + 1

                for attempt in range(1, attempts + 1):
                    try:
                        response = client.post(url, timeout=httpx_timeout, **post_kwargs)
                        response.raise_for_status()
                        break
                    except httpx.HTTPStatusError as exc:
                        status = int(exc.response.status_code) if exc.response is not None else None
                        if not is_retryable_http_status(status):
                            # F-168: a 401/403/404/... answer cannot be fixed by sending it again.
                            raise DestinationSendError(
                                f"Webhook send failed (HTTP {status}, not retried): {_http_status_text(exc)}",
                                http_status=status,
                            ) from exc
                        if attempt >= attempts:
                            invalidate_httpx_client(pool_key)
                            raise DestinationSendError(
                                f"Webhook send failed after retries: {_http_status_text(exc)}",
                                http_status=status,
                            ) from exc
                        time.sleep(max(backoff * (2 ** (attempt - 1)), 0))
                    except httpx.HTTPError as exc:
                        if attempt >= attempts:
                            invalidate_httpx_client(pool_key)
                            raise DestinationSendError(
                                f"Webhook send failed after retries: {exc}"
                            ) from exc
                        time.sleep(max(backoff * (2 ** (attempt - 1)), 0))
                delivered_event_count += len(batch)
        except DestinationSendError as exc:
            exc.delivered_event_count = delivered_event_count
            raise
        except httpx.HTTPError as exc:
            invalidate_httpx_client(pool_key)
            raise DestinationSendError(
                f"Webhook send failed: {exc}",
                delivered_event_count=delivered_event_count,
            ) from exc
