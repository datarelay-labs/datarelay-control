"""Webhook receiver runtime service.

Inbound HTTP concerns stay here; the actual event pipeline remains StreamRunner:
source adapter -> extraction -> mapping -> enrichment -> route fan-out -> delivery.
"""

from __future__ import annotations

import copy
import hmac
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.logs.models import DeliveryLog

from app.replay.models import REPLAY_STATUS_PENDING, StreamReplayEvent
from app.runtime.dataplane import json_loads, json_loads_many
from app.runners.stream_loader import load_stream_context
from app.runners.stream_runner import StreamRunner
from app.runners.webhook_turns import RETRY_AFTER_SECONDS, NoTurn, turn
from app.sources.adapters.webhook_receiver import WEBHOOK_PAYLOAD_CONFIG_KEY
from app.sources.models import Source
from app.streams.models import Stream
from app.streams.runtime_eligibility import push_ingest_paused

logger = logging.getLogger(__name__)

STREAM_PAUSED_MESSAGE = "Webhook receiver stream is paused. Start the Stream, then send the payload again."

DEFAULT_MAX_REQUEST_BYTES = 1_048_576
DEFAULT_SHARED_SECRET_HEADER = "X-GDC-Webhook-Secret"
WEBHOOK_SOURCE_TYPES = {"WEBHOOK_RECEIVER", "WEBHOOK", "WEBHOOK_PUSH"}


# Key of the stored rejection; producers get the published WEBHOOK_RECEIVER_DISABLED code.
PAUSED_REJECTION = "WEBHOOK_STREAM_PAUSED"


class WebhookReceiverError(Exception):
    status_code = 400
    error_code = "WEBHOOK_RECEIVER_ERROR"


class WebhookReceiverNotFound(WebhookReceiverError):
    status_code = 404
    error_code = "WEBHOOK_RECEIVER_NOT_FOUND"


class WebhookReceiverDisabled(WebhookReceiverError):
    status_code = 409
    error_code = "WEBHOOK_RECEIVER_DISABLED"


class WebhookReceiverPaused(WebhookReceiverDisabled):
    """A failure policy paused the Stream."""


class WebhookAuthFailed(WebhookReceiverError):
    status_code = 401
    error_code = "WEBHOOK_AUTH_FAILED"


class WebhookPayloadTooLarge(WebhookReceiverError):
    status_code = 413
    error_code = "WEBHOOK_PAYLOAD_TOO_LARGE"


class WebhookInvalidPayload(WebhookReceiverError):
    status_code = 400
    error_code = "WEBHOOK_INVALID_PAYLOAD"


class WebhookStreamBusy(WebhookReceiverError):
    """The payload was not taken: the sender still owns it and has to post it again."""

    status_code = 503
    error_code = "RUN_ALREADY_ACTIVE"
    retry_after_seconds = RETRY_AFTER_SECONDS


@dataclass(frozen=True)
class ResolvedWebhookReceiver:
    source: Source
    stream: Stream
    # Every enabled Stream of the source; each one gets the payload (BFS F-1311).
    active_streams: tuple[Stream, ...] = ()


def _norm_receiver_key(value: str) -> str:
    return str(value or "").strip()


def _norm_auth_mode(value: Any) -> str:
    mode = str(value or "no_auth").strip().lower().replace("-", "_")
    aliases = {
        "none": "no_auth",
        "off": "no_auth",
        "shared_secret": "shared_secret_header",
        "secret": "shared_secret_header",
        "header": "shared_secret_header",
        "bearer": "bearer_token",
        "token": "bearer_token",
    }
    return aliases.get(mode, mode)


def _header_get(headers: Mapping[str, str], name: str) -> str:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return str(value)
    return ""


def _extract_bearer(headers: Mapping[str, str]) -> str:
    raw = _header_get(headers, "Authorization")
    prefix = "bearer "
    if raw.lower().startswith(prefix):
        return raw[len(prefix) :].strip()
    return ""


def _parse_ndjson(body: bytes) -> list[dict[str, Any]]:
    numbered = [
        (line_no, line)
        for line_no, line in (
            (line_no, raw_line.strip())
            for line_no, raw_line in enumerate(body.decode("utf-8").splitlines(), start=1)
        )
        if line
    ]
    # All lines are decoded in one Rust data-plane call; failures surface in line order.
    parsed = json_loads_many([line for _, line in numbered])
    events: list[dict[str, Any]] = []
    for (line_no, _), (ok, value) in zip(numbered, parsed):
        if not ok:
            if isinstance(value, json.JSONDecodeError):
                raise WebhookInvalidPayload(f"Invalid NDJSON at line {line_no}: {value.msg}") from value
            raise value
        if not isinstance(value, dict):
            raise WebhookInvalidPayload(f"NDJSON line {line_no} must be a JSON object")
        events.append(value)
    return events


def parse_webhook_payload(body: bytes, content_type: str | None) -> Any:
    """Parse JSON object, JSON array, or NDJSON webhook request bodies."""

    ctype = str(content_type or "").split(";", maxsplit=1)[0].strip().lower()
    if not body.strip():
        raise WebhookInvalidPayload("Webhook payload body is empty")

    if ctype in {"application/x-ndjson", "application/jsonl", "text/x-jsonl"}:
        return _parse_ndjson(body)

    try:
        value = json_loads(body)
    except json.JSONDecodeError as json_exc:
        if ctype in {"text/plain", "application/octet-stream", ""} and b"\n" in body:
            return _parse_ndjson(body)
        raise WebhookInvalidPayload(f"Invalid JSON payload: {json_exc.msg}") from json_exc

    if isinstance(value, dict | list):
        return value
    raise WebhookInvalidPayload("Webhook payload must be a JSON object, JSON array, or NDJSON stream")


class WebhookReceiver:
    """Validate inbound webhooks and feed the standard StreamRunner pipeline."""

    def __init__(self, *, runner: StreamRunner | None = None) -> None:
        self.runner = runner or StreamRunner()

    def dispatch(
        self,
        db: Session,
        *,
        receiver_key: str,
        headers: Mapping[str, str],
        body: bytes,
        content_type: str | None,
    ) -> dict[str, Any]:
        resolved = self._resolve(db, receiver_key)
        self._validate_enabled(resolved)
        max_bytes = self._max_request_bytes(resolved.source)
        try:
            if len(body) > max_bytes:
                self._log_ingest_failure(
                    "webhook_payload_too_large",
                    resolved=resolved,
                    error_code=WebhookPayloadTooLarge.error_code,
                    message=f"Webhook payload exceeds {max_bytes} bytes",
                )
                raise WebhookPayloadTooLarge(f"Webhook payload exceeds {max_bytes} bytes")
            self._authenticate(resolved, headers)
            try:
                payload = parse_webhook_payload(body, content_type)
            except (WebhookInvalidPayload, UnicodeDecodeError) as exc:
                self._log_ingest_failure(
                    "webhook_invalid_payload",
                    resolved=resolved,
                    error_code=WebhookInvalidPayload.error_code,
                    message="Webhook payload is invalid",
                )
                if isinstance(exc, UnicodeDecodeError):
                    raise WebhookInvalidPayload("Webhook payload is not valid UTF-8") from exc
                raise
        except (WebhookAuthFailed, WebhookPayloadTooLarge, WebhookInvalidPayload) as exc:
            self._persist_ingest_rejection(db, resolved, exc.error_code)
            raise

        self._refuse_paused(db, resolved)
        # Ids first: a failed run rolls the session back and expires the rows.
        stream_ids = [int(row.id) for row in resolved.active_streams]
        # A post may wait for its turn; it must not keep a pooled connection meanwhile.
        db.rollback()
        if len(stream_ids) == 1:
            try:
                return self._run_stream(
                    db, stream_id=stream_ids[0], receiver_key=receiver_key, payload=payload, content_type=content_type
                )
            except WebhookStreamBusy as exc:
                self._persist_ingest_rejection(db, resolved, exc.error_code)
                raise
            except WebhookReceiverPaused:
                self._persist_ingest_rejection(db, resolved, PAUSED_REJECTION)
                raise
        summaries: list[dict[str, Any]] = []
        first_error: Exception | None = None
        for stream_id in stream_ids:
            try:
                summaries.append(
                    self._run_stream(
                        db,
                        stream_id=stream_id,
                        receiver_key=receiver_key,
                        # Runs may change the events in place; Streams must not see each other's work.
                        payload=copy.deepcopy(payload),
                        content_type=content_type,
                    )
                )
            except WebhookStreamBusy as exc:
                self._persist_ingest_rejection(db, resolved, exc.error_code, stream_id=stream_id)
                first_error = first_error or exc
            except Exception as exc:  # noqa: BLE001 - re-raised after the other Streams got the payload
                logger.exception("webhook_stream_run_failed stream_id=%s", stream_id)
                db.rollback()
                first_error = first_error or exc
        if first_error is not None:
            # Nothing holds the payload for the failed Stream, so the producer must send it again.
            raise first_error
        return self._combine_stream_summaries(summaries)

    @staticmethod
    def _combine_stream_summaries(summaries: list[dict[str, Any]]) -> dict[str, Any]:
        """One producer answer for a receiver that feeds several Streams."""

        combined = dict(summaries[0])
        reports = [dict(item.get("delivery") or {}) for item in summaries]
        statuses = {str(report.get("status") or "complete") for report in reports}
        status = statuses.pop() if len(statuses) == 1 else "partial"
        combined["delivery"] = {
            "status": status,
            "resend_not_needed": any(bool(report.get("resend_not_needed")) for report in reports),
            "message": " ".join(str(report["message"]) for report in reports if report.get("message")) or None,
        }
        for key in ("delivered_route_count", "failed_route_count", "held_route_count", "replay_pending_event_count"):
            combined["delivery"][key] = sum(int(report.get(key) or 0) for report in reports)
        for key in ("failed_route_ids", "replay_event_ids"):
            combined["delivery"][key] = [value for report in reports for value in (report.get(key) or [])]
        combined["streams"] = [
            {
                "stream_id": item.get("stream_id"),
                "run_id": item.get("run_id"),
                "outcome": item.get("outcome"),
                "delivery_status": report.get("status"),
            }
            for item, report in zip(summaries, reports)
        ]
        return combined

    def _run_stream(
        self,
        db: Session,
        *,
        stream_id: int,
        receiver_key: str,
        payload: Any,
        content_type: str | None,
    ) -> dict[str, Any]:
        try:
            with turn(stream_id, busy=StreamRunner.is_lock_held) as wait_until_free:
                while True:
                    wait_until_free()
                    # Loaded inside the turn: the configuration may have changed during the wait.
                    context = self._push_context(db, stream_id=stream_id, payload=payload, content_type=content_type)
                    run_started_at = datetime.now(timezone.utc)
                    summary = self.runner.run(context, db=db)
                    if str(summary.get("outcome") or "") != "skipped_lock":
                        break
                    db.rollback()
        except NoTurn as exc:
            raise WebhookStreamBusy(
                "The Stream is still processing earlier events, so this payload was not accepted. "
                f"Send it again in {RETRY_AFTER_SECONDS} seconds."
            ) from exc
        summary["receiver_key"] = _norm_receiver_key(receiver_key)
        summary["checkpoint_updated"] = False
        summary["delivery"] = self._delivery_report(
            db,
            stream_id=stream_id,
            summary=summary,
            run_started_at=run_started_at,
        )
        return summary

    @staticmethod
    def _push_context(db: Session, *, stream_id: int, payload: Any, content_type: str | None) -> Any:
        state = db.query(Stream.enabled, Stream.status).filter(Stream.id == stream_id).first()
        if state is None or not state[0]:
            # Stopped or deleted while the post waited for its turn.
            raise WebhookReceiverDisabled("Webhook receiver stream is disabled")
        if push_ingest_paused(state[1]):
            raise WebhookReceiverPaused(STREAM_PAUSED_MESSAGE)
        context = load_stream_context(db, stream_id, require_enabled_stream=True)
        context.persist_checkpoint = False
        context.checkpoint = {"type": "WEBHOOK_PUSH", "value": {}}
        source_config = dict(context.stream.get("source_config") or {})
        source_config[WEBHOOK_PAYLOAD_CONFIG_KEY] = payload
        source_config["webhook_content_type"] = content_type or ""
        context.stream["source_config"] = source_config
        context.stream["source_type"] = "WEBHOOK_RECEIVER"
        return context

    @staticmethod
    def _delivery_report(
        db: Session,
        *,
        stream_id: int,
        summary: Mapping[str, Any],
        run_started_at: datetime,
    ) -> dict[str, Any]:
        """Describe per-route delivery for the producer (push has no source to re-poll).

        A polled stream holds its checkpoint and re-fetches the same window, so a failed
        Route is retried on the next poll. A webhook push cannot be re-fetched: the events
        that a Route failed to deliver are held as replay events instead, and the producer
        must not resend (the Routes that delivered would receive duplicates).
        """

        failures = int(summary.get("route_delivery_failure_count") or 0)
        successes = int(summary.get("route_delivery_success_count") or 0)
        held_routes = int(summary.get("route_policy_quarantine_count") or 0) + int(
            summary.get("route_policy_review_count") or 0
        )
        if str(summary.get("outcome") or "") != "completed" or failures <= 0:
            # "held": nothing failed, but no Route delivered because a policy keeps the events.
            status = "held" if held_routes > 0 and successes == 0 and failures <= 0 else "complete"
        elif successes > 0:
            status = "partial"
        else:
            status = "failed"
        report: dict[str, Any] = {
            "status": status,
            "delivered_route_count": successes,
            "failed_route_count": failures,
            "held_route_count": held_routes,
            "failed_route_ids": [],
            "replay_pending_event_count": 0,
            "replay_event_ids": [],
            "resend_not_needed": status != "complete",
            "message": None,
        }
        if status == "held":
            report["message"] = (
                f"A policy holds this payload on {held_routes} route(s). Do not resend it; "
                "release or discard the held events on the Quarantine page."
            )
        if status in ("complete", "held"):
            return report
        try:
            rows = (
                db.query(StreamReplayEvent)
                .filter(StreamReplayEvent.stream_id == stream_id)
                .filter(StreamReplayEvent.status == REPLAY_STATUS_PENDING)
                .filter(StreamReplayEvent.created_at >= run_started_at)
                .order_by(StreamReplayEvent.id.asc())
                .all()
            )
        except Exception:
            logger.exception("webhook_delivery_report_replay_lookup_failed stream_id=%s", stream_id)
            rows = []
        report["replay_event_ids"] = [int(row.id) for row in rows]
        report["replay_pending_event_count"] = sum(int(row.event_count or 0) for row in rows)
        report["failed_route_ids"] = sorted({int(row.route_id) for row in rows if row.route_id is not None})
        held = (
            f"{report['replay_pending_event_count']} event(s) are held for replay on the failed route(s)"
            if rows
            else "the failed route(s) recorded no replay event (see Logs)"
        )
        lead = (
            f"Partial delivery: {successes} route(s) delivered, {failures} failed"
            if status == "partial"
            else f"Delivery failed on all {failures} route(s)"
        )
        report["message"] = (
            f"{lead}; {held}. Do not resend this payload (routes that delivered would receive duplicates); "
            "replay the held events from the Replay page after the destination recovers."
        )
        return report

    def _resolve(self, db: Session, receiver_key: str) -> ResolvedWebhookReceiver:
        key = _norm_receiver_key(receiver_key)
        if not key:
            raise WebhookReceiverNotFound("receiver_key is required")
        source = (
            db.query(Source)
            .filter(Source.source_type.in_(sorted(WEBHOOK_SOURCE_TYPES)))
            .filter(Source.config_json["receiver_key"].as_string() == key)
            .order_by(Source.id.asc())
            .first()
        )
        if source is None:
            self._log_ingest_failure(
                "webhook_receiver_not_found",
                receiver_key=key,
                error_code=WebhookReceiverNotFound.error_code,
                message="Webhook receiver not found",
            )
            raise WebhookReceiverNotFound("Webhook receiver not found")

        configured_stream_id = (source.config_json or {}).get("stream_id")
        query = db.query(Stream).filter(Stream.source_id == int(source.id)).order_by(Stream.id.asc())
        if configured_stream_id is not None:
            query = query.filter(Stream.id == int(configured_stream_id))
        streams = query.all()
        enabled = tuple(row for row in streams if bool(row.enabled))
        active = tuple(row for row in enabled if not push_ingest_paused(row.status))
        stream = next(iter((*active, *enabled, *streams)), None)
        if stream is None:
            self._log_ingest_failure(
                "webhook_stream_not_found",
                source=source,
                error_code="WEBHOOK_STREAM_NOT_FOUND",
                message="Webhook receiver has no stream",
            )
            raise WebhookReceiverNotFound("Webhook receiver stream not found")
        return ResolvedWebhookReceiver(source=source, stream=stream, active_streams=active)

    def _validate_enabled(self, resolved: ResolvedWebhookReceiver) -> None:
        if not bool(resolved.source.enabled):
            self._log_ingest_failure(
                "webhook_source_disabled",
                resolved=resolved,
                error_code=WebhookReceiverDisabled.error_code,
                message="Webhook receiver source is disabled",
            )
            raise WebhookReceiverDisabled("Webhook receiver source is disabled")
        if not bool(resolved.stream.enabled):
            self._log_ingest_failure(
                "webhook_stream_disabled",
                resolved=resolved,
                error_code=WebhookReceiverDisabled.error_code,
                message="Webhook receiver stream is disabled",
            )
            raise WebhookReceiverDisabled("Webhook receiver stream is disabled")

    def _refuse_paused(self, db: Session, resolved: ResolvedWebhookReceiver) -> None:
        """Every Stream of the receiver is paused: refuse, and leave a trace for the operator."""

        if resolved.active_streams:
            return
        exc = WebhookReceiverPaused(STREAM_PAUSED_MESSAGE)
        self._persist_ingest_rejection(db, resolved, PAUSED_REJECTION)
        raise exc

    def _authenticate(self, resolved: ResolvedWebhookReceiver, headers: Mapping[str, str]) -> None:
        cfg = resolved.source.config_json or {}
        auth = resolved.source.auth_json or {}
        mode = _norm_auth_mode(auth.get("auth_mode") or cfg.get("auth_mode") or cfg.get("webhook_auth_mode"))
        if mode == "no_auth":
            return
        if mode == "shared_secret_header":
            header_name = str(
                auth.get("header_name")
                or cfg.get("shared_secret_header_name")
                or cfg.get("auth_header_name")
                or DEFAULT_SHARED_SECRET_HEADER
            ).strip()
            expected = str(auth.get("shared_secret") or cfg.get("shared_secret") or "")
            actual = _header_get(headers, header_name)
            if expected and hmac.compare_digest(actual, expected):
                return
        elif mode == "bearer_token":
            expected = str(auth.get("bearer_token") or cfg.get("bearer_token") or cfg.get("token") or "")
            actual = _extract_bearer(headers)
            if expected and hmac.compare_digest(actual, expected):
                return
        else:
            self._log_ingest_failure(
                "webhook_auth_mode_invalid",
                resolved=resolved,
                error_code="WEBHOOK_AUTH_MODE_INVALID",
                message=f"Unsupported webhook auth mode: {mode}",
            )
            raise WebhookAuthFailed("Unsupported webhook auth mode")

        self._log_ingest_failure(
            "webhook_auth_failed",
            resolved=resolved,
            error_code=WebhookAuthFailed.error_code,
            message="Webhook authentication failed",
        )
        raise WebhookAuthFailed("Webhook authentication failed")

    def record_oversized_request(self, db: Session, receiver_key: str) -> None:
        """Record the bounded-read rejection only for an identifiable receiver."""
        try:
            resolved = self._resolve(db, receiver_key)
        except WebhookReceiverNotFound:
            return
        self._persist_ingest_rejection(db, resolved, WebhookPayloadTooLarge.error_code)

    @staticmethod
    def _persist_ingest_rejection(
        db: Session, resolved: ResolvedWebhookReceiver, error_code: str, *, stream_id: int | None = None
    ) -> None:
        """Commit one payload-free operational record, without entering the pipeline.

        Retain the producer's rejection even if telemetry storage is unavailable.
        The only persisted text comes from a fixed allowlist, never producer input.
        """
        failures = {
            PAUSED_REJECTION: (
                "webhook_stream_paused",
                "Webhook payload was not accepted because the Stream is paused",
                409,
            ),
            "WEBHOOK_AUTH_FAILED": ("webhook_auth_failed", "Webhook authentication rejected", 401),
            "WEBHOOK_PAYLOAD_TOO_LARGE": ("webhook_payload_too_large", "Webhook payload exceeds the configured size limit", 413),
            "WEBHOOK_INVALID_PAYLOAD": ("webhook_invalid_payload", "Webhook payload is invalid", 400),
            "RUN_ALREADY_ACTIVE": (
                "webhook_stream_busy",
                "Webhook payload was not accepted because the Stream was still processing earlier events; "
                "the sender was told to send it again",
                503,
            ),
        }
        stage, message, http_status = failures[error_code]
        try:
            db.add(DeliveryLog(
                connector_id=int(resolved.source.connector_id),
                stream_id=stream_id if stream_id is not None else int(resolved.stream.id),
                stage=stage, level="WARN", status="REJECTED",
                message=message,
                error_code=WebhookReceiverDisabled.error_code if error_code == PAUSED_REJECTION else error_code,
                http_status=http_status,
                payload_sample={},
            ))
            db.commit()
        except SQLAlchemyError:
            db.rollback()
            logger.warning("%s", {"stage": "webhook_rejection_log_failed", "error_code": error_code})

    def max_request_bytes_for_key(self, db: Session, receiver_key: str) -> int:
        """Look up configured max body size without consuming the request body.

        Returns ``DEFAULT_MAX_REQUEST_BYTES`` when the receiver is unknown so the
        HTTP layer can still refuse oversized bodies before ``request.body()``.
        """

        key = _norm_receiver_key(receiver_key)
        if not key:
            return DEFAULT_MAX_REQUEST_BYTES
        source = (
            db.query(Source)
            .filter(Source.source_type.in_(sorted(WEBHOOK_SOURCE_TYPES)))
            .filter(Source.config_json["receiver_key"].as_string() == key)
            .order_by(Source.id.asc())
            .first()
        )
        if source is None:
            return DEFAULT_MAX_REQUEST_BYTES
        return self._max_request_bytes(source)

    def _max_request_bytes(self, source: Source) -> int:
        raw = (source.config_json or {}).get("max_request_bytes", DEFAULT_MAX_REQUEST_BYTES)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_MAX_REQUEST_BYTES
        return max(1024, min(value, 10 * 1024 * 1024))

    def _log_ingest_failure(
        self,
        stage: str,
        *,
        resolved: ResolvedWebhookReceiver | None = None,
        source: Source | None = None,
        receiver_key: str | None = None,
        error_code: str,
        message: str,
    ) -> None:
        src = source or (resolved.source if resolved is not None else None)
        stream = resolved.stream if resolved is not None else None
        logger.warning(
            "%s",
            {
                "stage": stage,
                "receiver_key": receiver_key or ((src.config_json or {}).get("receiver_key") if src is not None else None),
                "connector_id": int(src.connector_id) if src is not None else None,
                "source_id": int(src.id) if src is not None else None,
                "stream_id": int(stream.id) if stream is not None else None,
                "error_code": error_code,
                "message": message,
            },
        )
