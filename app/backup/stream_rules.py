"""Shared configuration transfer for persisted Stream governance rules.

Only configuration columns travel: primary keys, finding references and
timestamps remain local to the source. Direct clones use the same codec
without external export masking. ``wizard_owned`` marks the rules Edit Stream may
replace, so a cloned or imported Stream stays editable (BFS F-1421).
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.classification.models import StreamClassificationRule
from app.classification.schemas import ClassificationRuleCreateRequest
from app.protection.models import (
    WIZARD_RULE_KIND_CLASSIFICATION,
    WIZARD_RULE_KIND_POLICY,
    WIZARD_RULE_KIND_PROTECTION,
    StreamPolicyRule,
    StreamProtectionRule,
    StreamWizardRuleOwner,
)
from app.protection.policy_schemas import PolicyRuleCreateRequest
from app.protection.schemas import ProtectionRuleDirectEntry
from app.protection.wizard_rules import wizard_owned_rule_ids
from app.security.secrets import MASKED_SECRET_SENTINEL, mask_secrets_and_pem


_RULES = (
    ("protection_rules", StreamProtectionRule,
     ("field_path", "sensitivity_class", "protection_mode", "enabled", "created_by")),
    ("classification_rules", StreamClassificationRule,
     ("name", "enabled", "condition_json", "classification_level")),
    ("policy_rules", StreamPolicyRule,
     ("name", "enabled", "condition_json", "action_type")),
)


_OWNER_KINDS = {
    StreamProtectionRule: WIZARD_RULE_KIND_PROTECTION,
    StreamClassificationRule: WIZARD_RULE_KIND_CLASSIFICATION,
    StreamPolicyRule: WIZARD_RULE_KIND_POLICY,
}


def stream_rule_rows(
    db: Session, stream_ids: list[int], *, mask: bool
) -> dict[int, dict[str, Any]]:
    """Load all three rule types in deterministic order, scoped to selected Streams."""
    result: dict[int, dict[str, Any]] = {}
    if not stream_ids:
        return result
    owned = {stream_id: wizard_owned_rule_ids(db, stream_id) for stream_id in stream_ids}
    for key, model, fields in _RULES:
        for row in db.query(model).filter(model.stream_id.in_(stream_ids)).order_by(model.id).all():
            values = {field: deepcopy(getattr(row, field)) for field in fields}
            if mask:
                values = mask_secrets_and_pem(values)
            if int(row.id) in owned[int(row.stream_id)][_OWNER_KINDS[model]]:
                values["wizard_owned"] = True
            result.setdefault(int(row.stream_id), {}).setdefault(key, []).append(values)
    return result


def add_stream_rules(db: Session, stream_id: int, data: dict[str, Any]) -> None:
    """Restore validated configuration, assigning only the new parent identity."""
    for key, model, fields in _RULES:
        for row in data.get(key) or []:
            values = {field: deepcopy(row[field]) for field in fields if field in row}
            values.setdefault("enabled", True)
            if model is StreamProtectionRule:
                values.setdefault("created_by", "import")
            rule = model(stream_id=stream_id, **values)
            db.add(rule)
            if row.get("wizard_owned") is True:
                db.flush()
                db.add(
                    StreamWizardRuleOwner(stream_id=stream_id, rule_kind=_OWNER_KINDS[model], rule_id=int(rule.id))
                )


def _has_mask(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_has_mask(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_mask(v) for v in value)
    return isinstance(value, str) and MASKED_SECRET_SENTINEL in value


def stream_rule_issues(data: dict[str, Any]) -> list[str]:
    """Validate optional rule lists before any database mutation.

    A masked condition must be repaired in the bundle and previewed again;
    interpreting a redacted comparison could silently change policy behavior.
    """
    issues: list[str] = []
    paths: set[str] = set()
    for key, model, fields in _RULES:
        if key not in data:
            continue
        rows = data[key]
        if not isinstance(rows, list):
            issues.append(f"{key} must be an array")
            continue
        for i, row in enumerate(rows):
            label = f"{key}[{i}]"
            if not isinstance(row, dict):
                issues.append(f"{label} must be an object")
                continue
            schema = {
                StreamProtectionRule: ProtectionRuleDirectEntry,
                StreamClassificationRule: ClassificationRuleCreateRequest,
                StreamPolicyRule: PolicyRuleCreateRequest,
            }[model]
            try:
                schema.model_validate(row, strict=True)
            except ValidationError:
                # Do not expose raw rule values (including secret-bearing conditions).
                issues.append(f"{label} has invalid rule fields or condition")
            if model is StreamPolicyRule and "action_type" not in row:
                issues.append(f"{label}.action_type is required")
            if model is StreamProtectionRule:
                path = row.get("field_path")
                if isinstance(path, str) and (path != path.strip() or not path.startswith("$")):
                    issues.append(f"{label}.field_path must be a canonical JSON path")
            if "created_by" in row and model is StreamProtectionRule:
                value = row["created_by"]
                if not isinstance(value, str) or not value.strip() or len(value) > 128:
                    issues.append(f"{label}.created_by is invalid")
            if "wizard_owned" in row and not isinstance(row["wizard_owned"], bool):
                issues.append(f"{label}.wizard_owned must be true or false")
            if _has_mask(row):
                issues.append(f"{label} contains a masked value; restore the rule before import")
            if model is StreamProtectionRule:
                path = row.get("field_path")
                if isinstance(path, str):
                    if path in paths:
                        issues.append("protection_rules contains duplicate field_path entries")
                    paths.add(path)
    return issues
