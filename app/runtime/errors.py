"""Platform-wide exception hierarchy — stage/error_code attached at call sites later."""

from __future__ import annotations

import re
from typing import Any


_ERRNO_PREFIX = re.compile(r"\[Errno -?\d+\] ")


def without_errno(message: str) -> str:
    """Operators read "Connection refused", not the number in front of it."""

    return _ERRNO_PREFIX.sub("", message)


class PlatformError(Exception):
    """Base error for all connector platform failures."""


class SourceFetchError(PlatformError):
    """Source adapter failed (HTTP/DB/webhook ingest).

    Optional ``detail`` is sanitized (masked secrets) for API / UI diagnostics.
    """

    def __init__(self, message: str, *, detail: dict[str, Any] | None = None) -> None:
        super().__init__(without_errno(message))
        self.detail = dict(detail or {})


class MappingError(PlatformError):
    """Field mapping / JSONPath extraction failed."""


class ParserError(PlatformError):
    """JSONPath expression parse/evaluation failure at compile time."""


class EnrichmentError(PlatformError):
    """Static/calculated enrichment failed."""


# 4xx responses that can succeed on a later attempt. Every other 4xx is a request or
# authorization problem that a retry cannot fix (for example 401 or 403).
RETRYABLE_4XX_STATUSES = frozenset({408, 425, 429})


def is_retryable_http_status(status: int | None) -> bool:
    """False for HTTP client errors a retry cannot fix (4xx except 408/425/429)."""

    if status is None:
        return True
    if 400 <= status < 500:
        return status in RETRYABLE_4XX_STATUSES
    return True


class DestinationSendError(PlatformError):
    """Syslog or webhook delivery failed.

    ``delivered_event_count`` is the number of leading events confirmed delivered before
    the failure (chunked senders); ``None`` means unknown and the whole batch is retried.
    """

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        delivered_event_count: int | None = None,
    ) -> None:
        super().__init__(without_errno(message))
        self.http_status = http_status
        self.delivered_event_count = delivered_event_count


class ProtectionApplicationError(PlatformError):
    """Configured protection could not be applied safely; delivery must stop."""

    def __init__(self, *, field_path: str, rule_id: int | None = None) -> None:
        self.field_path = field_path
        self.rule_id = rule_id
        rule = f" rule {rule_id}" if rule_id is not None else ""
        super().__init__(f"protection action failed for {field_path or 'configured field'}{rule}; delivery blocked")


class PreviewSideEffectRequiredError(PlatformError):
    """The real evaluator requires persistence unavailable in a no-write preview."""

    def __init__(self, *, stage: str) -> None:
        self.stage = stage
        super().__init__(f"{stage} requires persisted state unavailable in a no-write preview")


class QuarantinePersistenceError(PlatformError):
    """A quarantine decision could not be durably recorded."""

    def __init__(self, *, route_id: int) -> None:
        self.route_id = route_id
        super().__init__(f"quarantine persistence failed for route {route_id}; delivery blocked")


class CheckpointError(PlatformError):
    """Checkpoint read/write violated safety rules."""


class RateLimitError(PlatformError):
    """Source or destination throttling triggered."""


class PreviewRequestError(Exception):
    """Preview / HTTP API test path validation failure (maps to HTTPException in routers)."""

    def __init__(self, status_code: int, detail: dict[str, Any]) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(str(detail))
