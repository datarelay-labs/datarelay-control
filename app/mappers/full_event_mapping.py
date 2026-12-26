"""Full-event mapping modes (JSONata / regex config) for preview and runtime.

The per-field advanced transforms and both full-event modes run in the Rust
data plane (built-in JSONata and Python-``re``-compatible regex engines). This
module keeps the control-plane side: configuration helpers and the result
dataclass shared with preview/debug.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.runtime import dataplane as _dataplane


def jsonata_engine_available() -> bool:
    """True: the JSONata engine is built into the Rust data plane."""

    return True


FIELD_MAPPINGS_META_KEYS = frozenset(
    {
        "transform_rules",
        "advanced_fields",
        "mapping_mode",
        "jsonata_expression",
        "regex_rules",
        "preserve_source_fields",
        "unmapped_fields_policy",
    }
)

_FULL_EVENT_JSONATA = "full_event_jsonata"
_FULL_EVENT_REGEX = "full_event_regex"


@dataclass(frozen=True, slots=True)
class FieldTransformRuleResult:
    output_field: str
    mode: str
    rule_id: str | None
    success: bool
    value: Any = None
    recovered_via_default: bool = False
    warning_message: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    executed: bool = True
    blocked: bool = False


def _field_transform_result(fields: tuple[Any, ...]) -> FieldTransformRuleResult:
    return FieldTransformRuleResult(*fields)


def evaluate_field_transform_rule(
    event: dict[str, Any],
    rule: dict[str, Any],
) -> FieldTransformRuleResult:
    """Evaluate one persisted per-field JSONata/Regex rule against the current event context."""

    return _field_transform_result(_dataplane.evaluate_field_transform_rule(event, rule))


def extract_field_transform_rules(
    config: dict[str, Any] | None,
    key: str,
) -> list[dict[str, Any]]:
    if not isinstance(config, dict):
        return []
    raw = config.get(key)
    if not isinstance(raw, list):
        return []
    return [dict(item) for item in raw if isinstance(item, dict)]


def apply_field_transform_rules(
    event: dict[str, Any],
    rules: list[dict[str, Any]],
    *,
    initial_output: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[FieldTransformRuleResult]]:
    """Apply ordered per-field transforms while exposing the same runtime results to preview/debug."""

    output, results = _dataplane.apply_field_transform_rules(event, rules, initial_output)
    return output, [_field_transform_result(item) for item in results]


def get_mapping_mode(field_mappings: dict[str, Any] | None) -> str | None:
    if not isinstance(field_mappings, dict):
        return None
    raw = field_mappings.get("mapping_mode")
    if raw is None:
        return None
    mode = str(raw).strip().lower()
    return mode or None


def is_full_event_mapping(field_mappings: dict[str, Any] | None) -> bool:
    mode = get_mapping_mode(field_mappings)
    return mode in {_FULL_EVENT_JSONATA, _FULL_EVENT_REGEX}


def extract_basic_jsonpath_mappings(field_mappings: dict[str, Any] | None) -> dict[str, str]:
    """Plain JSONPath output→path entries; skips meta keys and non-string values."""

    if not isinstance(field_mappings, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in field_mappings.items():
        if key in FIELD_MAPPINGS_META_KEYS or str(key).startswith("_"):
            continue
        if isinstance(value, str):
            path = value.strip()
            if path:
                out[str(key)] = path
    return out


def apply_full_event_regex_mapping(
    event: dict[str, Any],
    field_mappings: dict[str, Any],
) -> tuple[dict[str, Any], list[str], list[str]]:
    """``full_event_regex``: build the event from ``regex_rules`` captures."""

    mapped, errors, warnings = _dataplane.apply_full_event_regex_mapping(event, field_mappings)
    return mapped, errors, warnings


def apply_full_event_jsonata_mapping(
    event: dict[str, Any],
    field_mappings: dict[str, Any],
) -> tuple[dict[str, Any], list[str], list[str]]:
    """``full_event_jsonata``: the event is the object returned by ``jsonata_expression``."""

    mapped, errors, warnings = _dataplane.apply_full_event_jsonata_mapping(event, field_mappings)
    return mapped, errors, warnings


def apply_full_event_mapping(
    event: dict[str, Any],
    field_mappings: dict[str, Any],
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Apply the full-event mapping mode selected by ``field_mappings``.

    Raises:
        MappingError: ``event`` is not a dict or the mode is not a full-event mode.
    """

    mapped, errors, warnings = _dataplane.apply_full_event_mapping(event, field_mappings)
    return mapped, errors, warnings


__all__ = [
    "FIELD_MAPPINGS_META_KEYS",
    "FieldTransformRuleResult",
    "apply_field_transform_rules",
    "apply_full_event_jsonata_mapping",
    "apply_full_event_mapping",
    "apply_full_event_regex_mapping",
    "evaluate_field_transform_rule",
    "extract_basic_jsonpath_mappings",
    "extract_field_transform_rules",
    "get_mapping_mode",
    "is_full_event_mapping",
]
