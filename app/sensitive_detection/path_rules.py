"""Field-name sensitive detection rules and false-positive policy (M5).

The rules run in the Rust data plane (``drc-protect``). The control plane owns
the configuration they depend on: the declared secret field names.
"""

from __future__ import annotations

from app.runtime.dataplane import SensitiveDetector, leaf_segment
from app.security.secrets import SENSITIVE_FIELD_NAMES

SENSITIVE_DETECTOR = SensitiveDetector(sorted(SENSITIVE_FIELD_NAMES))


def evaluate_field_name_rules(field_path: str) -> list[dict[str, str]]:
    """Return detection hits for one path (multiple classes allowed)."""

    return SENSITIVE_DETECTOR.evaluate_field_name_rules(field_path)


__all__ = ["SENSITIVE_DETECTOR", "evaluate_field_name_rules", "leaf_segment"]
