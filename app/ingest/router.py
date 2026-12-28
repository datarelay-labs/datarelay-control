"""Runtime ingest endpoints for push-based sources."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from app.database import get_db
from app.ingest.body_limits import read_request_body_capped
from app.runners.ai_proxy_receiver import AiProxyReceiver, AiProxyReceiverError
from app.runners.webhook_receiver import WebhookReceiver, WebhookReceiverError
from app.runners.webhook_turns import MAX_WAITING_POSTS
from app.runtime.errors import EnrichmentError, MappingError

router = APIRouter()

# Posts wait here for their Stream; the shared default executor must stay free for the other endpoints, and
# there are more threads than waiting posts so that the refusal past the limit is answered at once.
_WEBHOOK_EXECUTOR = ThreadPoolExecutor(max_workers=MAX_WAITING_POSTS + 8, thread_name_prefix="webhook-ingest")


@router.post("/webhook/{receiver_key}")
async def ingest_webhook(
    receiver_key: str,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Receive an authenticated webhook event batch and run the stream pipeline.

    HTTP 200 / ``accepted: true`` keeps meaning "the payload was received and processed";
    ``delivery_status`` (``complete`` | ``partial`` | ``failed``) and the
    ``X-GDC-Delivery-Status`` header say whether every Route delivered. Undelivered events
    are held for replay, so producers must not resend on ``partial`` / ``failed``.

    Posts for a Stream that is still processing wait for their turn. HTTP 503 with ``Retry-After`` means
    the wait ran out and the payload was not taken: the producer has to send it again.
    """

    receiver = WebhookReceiver()
    loop = asyncio.get_running_loop()
    max_bytes = await loop.run_in_executor(
        _WEBHOOK_EXECUTOR, partial(receiver.max_request_bytes_for_key, db, receiver_key)
    )
    # Do not keep a pooled connection while the body arrives or the post waits.
    db.rollback()
    try:
        body = await read_request_body_capped(request, max_bytes)
    except HTTPException as exc:
        if exc.status_code == 413:
            receiver.record_oversized_request(db, receiver_key)
        raise
    try:
        summary = await loop.run_in_executor(
            _WEBHOOK_EXECUTOR,
            partial(
                receiver.dispatch,
                db,
                receiver_key=receiver_key,
                headers=dict(request.headers),
                body=body,
                content_type=request.headers.get("content-type"),
            ),
        )
    except WebhookReceiverError as exc:
        retry_after = getattr(exc, "retry_after_seconds", None)
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error_code": exc.error_code, "message": str(exc)},
            headers={"Retry-After": str(retry_after)} if retry_after else None,
        ) from exc
    except (MappingError, EnrichmentError) as exc:
        # Nothing holds the payload; the reason is in the Stream's events, not in the producer's answer.
        raise HTTPException(
            status_code=500,
            detail={
                "error_code": "WEBHOOK_TRANSFORM_FAILED",
                "message": (
                    "The payload was not accepted because the Transform of this Stream failed. "
                    "Send it again after the Transform is fixed."
                ),
            },
        ) from exc
    delivery = (summary or {}).get("delivery") if isinstance(summary, dict) else None
    delivery_status = str((delivery or {}).get("status") or "complete")
    response.headers["X-GDC-Delivery-Status"] = delivery_status
    return {"accepted": True, "delivery_status": delivery_status, "delivery": delivery, "summary": summary}


@router.post("/ai/{stream_slug}/v1/chat/completions")
async def ingest_ai_chat_completions(
    stream_slug: str,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """OpenAI-compatible sync ingress for AI proxy streams."""

    body = await request.body()
    receiver = AiProxyReceiver()
    client_ip = request.client.host if request.client is not None else ""
    loop = asyncio.get_event_loop()
    try:
        result = await loop.run_in_executor(
            None,
            partial(
                receiver.dispatch,
                db,
                stream_slug=stream_slug,
                headers=dict(request.headers),
                body=body,
                content_type=request.headers.get("content-type"),
                client_ip=client_ip,
            ),
        )
    except AiProxyReceiverError as exc:
        detail: dict[str, object] = {"error_code": exc.error_code, "message": str(exc)}
        request_id = getattr(exc, "request_id", None)
        if request_id:
            detail["request_id"] = request_id
        policy_stage = getattr(exc, "stage", None)
        if policy_stage:
            detail["policy_stage"] = policy_stage
        policy_name = getattr(exc, "policy_name", None)
        if policy_name:
            detail["policy_name"] = policy_name
        raise HTTPException(status_code=exc.status_code, detail=detail) from exc

    return dict(result["provider_response"])
