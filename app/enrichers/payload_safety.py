"""Strip internal enrichment keys from delivery-bound events.

Every ``__``-prefixed key (``__rules``, ``__computed``, ``__preview``, ...) is
removed at any depth by the Rust data plane; the input is never modified.
"""

from __future__ import annotations

from app.runtime.dataplane import sanitize_delivery_event

__all__ = ["sanitize_delivery_event"]
