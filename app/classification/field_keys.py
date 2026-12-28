"""Event field names for classification output."""

from __future__ import annotations

from typing import Any

from app.runtime.dataplane import classification_level_values
from app.runtime.dataplane import stamp_classification_level as _native_stamp_classification_level

CLASSIFICATION_LEVEL_FIELD = "classification_level"
CLASSIFICATION_LEVEL_GDC_FIELD = "classification_level_gdc"


def read_classification_level(event: dict[str, Any]) -> str | None:
    """``str`` of ``classification_level_gdc``, else of ``classification_level``, else None."""

    return classification_level_values([event], dicts_only=False)[0]


def read_classification_levels(events: list[Any]) -> list[str | None]:
    """:func:`read_classification_level` for every dict event (None for non-dicts), one batch call."""

    return classification_level_values(events)


def stamp_classification_levels(events: list[Any], level: str) -> int:
    """Stamp ``level`` on every dict event; returns the number of stamped events.

    Uses ``classification_level``, or ``classification_level_gdc`` when the event
    already carries a source ``classification_level`` field.
    """

    return _native_stamp_classification_level(events, level)


def stamp_classification_level(event: dict[str, Any], level: str) -> None:
    stamp_classification_levels([event], level)
