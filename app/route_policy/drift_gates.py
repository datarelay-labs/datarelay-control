"""Shared schema drift signals with route-aware escalation (M13.5)."""

from __future__ import annotations

from typing import Any

def derive_drift_gates(
    schema_drift_policy_result: Any | None,
) -> tuple[bool, bool]:
    """Return actual schema-drift gates; delivery behavior is evaluated separately."""

    review_required = False
    quarantine_required = False

    if schema_drift_policy_result is not None:
        if bool(getattr(schema_drift_policy_result, "should_quarantine", False)):
            quarantine_required = True
        batch_action = str(getattr(schema_drift_policy_result, "batch_action", "") or "")
        if batch_action == "require_review":
            review_required = True
        review_fields = getattr(schema_drift_policy_result, "review_fields", None)
        if review_fields:
            review_required = True

    return review_required, quarantine_required
