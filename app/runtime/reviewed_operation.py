"""Shared internal identity validation for reviewed Stream operations.

An operation UUID and review fingerprint are correlation, not authority.
"""
from dataclasses import dataclass, field
from uuid import UUID

from fastapi import Request
from app.audit.service import audit_actor_from_request


class ReviewedOperationRejected(ValueError):
    pass


@dataclass(frozen=True, repr=False)
class ReviewedStreamOperation:
    stream_id: int
    operation_id: str
    review_fingerprint: str
    request: Request = field(repr=False)
    _identity: tuple[int, str, str] = field(init=False, repr=False)

    def __post_init__(self):
        if type(self.stream_id) is not int or self.stream_id <= 0:
            raise ReviewedOperationRejected("REVIEWED_OPERATION_INVALID")
        try:
            if type(self.operation_id) is not str or str(UUID(self.operation_id)) != self.operation_id:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise ReviewedOperationRejected("REVIEWED_OPERATION_INVALID") from None
        digest = self.review_fingerprint
        if type(digest) is not str or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ReviewedOperationRejected("REVIEWED_OPERATION_INVALID")
        object.__setattr__(self, '_identity', self._current_actor())

    def _current_actor(self):
        if not isinstance(self.request, Request):
            raise ReviewedOperationRejected("REVIEWED_OPERATION_ACTOR_REQUIRED")
        actor = audit_actor_from_request(self.request)
        ctx = getattr(self.request.state, "auth", None)
        if (type(actor.actor_user_id) is not int or actor.actor_user_id <= 0
                or not actor.actor_username or not isinstance(getattr(ctx, "role", None), str)):
            raise ReviewedOperationRejected("REVIEWED_OPERATION_ACTOR_REQUIRED")
        return actor.actor_user_id, actor.actor_username, ctx.role

    def actor(self):
        if self._current_actor() != self._identity:
            raise ReviewedOperationRejected("REVIEWED_OPERATION_CONTEXT_MISMATCH")
        return self._identity
