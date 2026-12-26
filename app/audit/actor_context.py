"""Username of the authenticated request that is being handled.

Services that journal a configuration change do not always receive the request. The auth
middleware publishes the actor here, so a change saved in the browser is attributed to the
operator and only background work is recorded as ``system`` (BFS F-1307).
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

_current_actor: ContextVar[str | None] = ContextVar("audit_actor", default=None)


def publish_request_actor(request: Any) -> None:
    username = str(getattr(getattr(getattr(request, "state", None), "auth", None), "username", None) or "").strip()
    _current_actor.set(username if username and username != "anonymous" else None)


def current_actor(default: str = "system") -> str:
    return _current_actor.get() or default
