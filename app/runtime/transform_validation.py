"""Refuse Transform rules that can never run, at save and at Stream start (BFS F-2727, F-2733).

Only errors that make a rule unusable for every event are refused here: a JSONata, regex or
expression syntax error, or a missing expression or pattern. The checks use the engines of
the data plane, so a rule that is accepted here also compiles at runtime.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy.orm import Session

from app.enrichers.rule_validation import validate_enrichment_json
from app.enrichments.models import Enrichment
from app.mappers.full_event_mapping import (
    extract_basic_jsonpath_mappings,
    extract_field_transform_rules,
    get_mapping_mode,
    is_full_event_mapping,
)
from app.mappings.models import Mapping
from app.route_transform.models import RouteEnrichment, RouteMapping
from app.routes.models import Route
from app.runtime.dataplane import find_values, validate_jsonata, validate_regex
from app.runtime.errors import MappingError, ParserError

# [*], .*, .. and [1:3] match several values; quoted names may contain the same characters.
_MANY_VALUES = re.compile(r"\*|\.\.|\[[^\]]*:[^\]]*\]")
_QUOTED_NAME = re.compile(r"'[^']*'|\"[^\"]*\"")

TRANSFORM_CONFIG_INVALID = "TRANSFORM_CONFIG_INVALID"

_UNUSABLE_RULE_CODES = frozenset(
    {
        "calculated_expression_empty",
        "calculated_expression_malformed",
        "calculated_expression_unsupported",
        "conditional_invalid",
        "jsonata_expression_required",
        "jsonata_expression_invalid",
        "regex_pattern_required",
        "regex_pattern_invalid",
    }
)


class TransformConfigError(ValueError):
    """At least one Transform rule cannot run; the message names the first one."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__(problems[0])
        self.problems = problems

    def to_detail(self) -> dict[str, Any]:
        return {"error_code": TRANSFORM_CONFIG_INVALID, "message": str(self), "problems": list(self.problems)}


def enrichment_problems(enrichment: dict[str, Any] | None) -> list[str]:
    result = validate_enrichment_json(enrichment if isinstance(enrichment, dict) else None)
    return [
        f'Transform rule "{issue.target_field or "without a name"}": {issue.message}'
        for issue in result.errors()
        if issue.code in _UNUSABLE_RULE_CODES
    ]


def _full_event_regex_problems(field_mappings: dict[str, Any]) -> list[str]:
    raw = field_mappings.get("regex_rules")
    rules = [rule for rule in raw if isinstance(rule, dict)] if isinstance(raw, list) else []
    if not rules:
        return ["Full-event Regex: at least one rule is required"]
    problems: list[str] = []
    for index, rule in enumerate(rules, start=1):
        name = str(rule.get("output_field") or rule.get("field") or "").strip()
        label = f'Full-event Regex rule "{name}"' if name else f"Full-event Regex rule {index}"
        pattern = str(rule.get("pattern") or "").strip()
        source = str(rule.get("source_path") or rule.get("path") or "").strip()
        if not name or not source or not pattern:
            problems.append(f"{label}: output field, source path and pattern are required")
            continue
        error = validate_regex(pattern)
        if error is not None:
            problems.append(f"{label}: Invalid regex pattern: {error}")
    return problems


def _basic_path_problems(field_mappings: dict[str, Any], *, saving: bool) -> list[str]:
    """Field rows whose JSONPath cannot be read, and on save those that select more than one value (F-2826, F-2832).

    A field row delivers the first match only. A Stream saved earlier with such a path still starts.
    """

    problems: list[str] = []
    for field, path in extract_basic_jsonpath_mappings(field_mappings).items():
        try:
            find_values({}, path)
        except (MappingError, ParserError):
            problems.append(f'Field "{field}": Invalid JSONPath {path}')
            continue
        if saving and _MANY_VALUES.search(_QUOTED_NAME.sub("", path)):
            problems.append(
                f'Field "{field}": {path} selects several values, and a field row delivers only one. '
                "Select one item, for example with [0], or use a JSONata rule to deliver all values as a list"
            )
    return problems


def field_mapping_problems(field_mappings: dict[str, Any] | None, *, saving: bool = False) -> list[str]:
    if not isinstance(field_mappings, dict):
        return []
    if not is_full_event_mapping(field_mappings):
        return [
            *_basic_path_problems(field_mappings, saving=saving),
            *enrichment_problems({"advanced_fields": extract_field_transform_rules(field_mappings, "transform_rules")}),
        ]
    if get_mapping_mode(field_mappings) == "full_event_regex":
        return _full_event_regex_problems(field_mappings)
    expression = str(field_mappings.get("jsonata_expression") or "").strip()
    if not expression:
        return ["Full-event JSONata: an expression is required"]
    error = validate_jsonata(expression)
    return [f"Full-event JSONata: Invalid JSONata expression: {error}"] if error is not None else []


def assert_transform_can_run(
    *,
    field_mappings: dict[str, Any] | None = None,
    enrichment: dict[str, Any] | None = None,
) -> None:
    """Raise :class:`TransformConfigError` when a rule of the given config can never run."""

    problems = [*field_mapping_problems(field_mappings, saving=True), *enrichment_problems(enrichment)]
    if problems:
        raise TransformConfigError(problems)


def assert_stream_transform_can_run(db: Session, stream_id: int) -> None:
    """Check the saved Transform of a Stream and of its enabled Routes before Start."""

    problems: list[str] = []
    mapping = db.query(Mapping).filter(Mapping.stream_id == stream_id).first()
    if mapping is not None:
        problems += field_mapping_problems(mapping.field_mappings_json)
    enrichment = db.query(Enrichment).filter(Enrichment.stream_id == stream_id).first()
    if enrichment is not None and enrichment.enabled:
        problems += enrichment_problems(enrichment.enrichment_json)

    route_ids = [row.id for row in db.query(Route.id).filter(Route.stream_id == stream_id, Route.enabled.is_(True))]
    if route_ids:
        for row in db.query(RouteMapping).filter(RouteMapping.route_id.in_(route_ids)).order_by(RouteMapping.route_id):
            problems += [f"Route {row.route_id}: {text}" for text in field_mapping_problems(row.field_mappings_json)]
        for row in (
            db.query(RouteEnrichment).filter(RouteEnrichment.route_id.in_(route_ids)).order_by(RouteEnrichment.route_id)
        ):
            if row.enabled:
                problems += [f"Route {row.route_id}: {text}" for text in enrichment_problems(row.enrichment_json)]
    if problems:
        raise TransformConfigError(problems)
