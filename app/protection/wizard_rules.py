"""Atomic replace of the Stream Wizard's data-protection rules.

The wizard writes three kinds of Stream rule from one operator intent: field
protection, policy and classification. Each row it writes is recorded in
``stream_wizard_rule_owners``. A later save from Edit Stream replaces exactly
those rows in one transaction; when the Stream also has rules the wizard did not
write, the save is refused and nothing changes. A rule made by "Apply protection"
on a sensitive finding counts as the editor's: Edit Stream shows it with the other
rules, so it must also be able to change or remove it (BFS F-1404).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.classification.models import StreamClassificationRule
from app.classification.operator_workflow import create_classification_rule
from app.protection.models import (
    WIZARD_RULE_KIND_CLASSIFICATION,
    WIZARD_RULE_KIND_POLICY,
    WIZARD_RULE_KIND_PROTECTION,
    StreamPolicyRule,
    StreamProtectionRule,
    StreamWizardRuleOwner,
)
from app.protection.operator_workflow import upsert_protection_rules_direct_bulk
from app.protection.policy_operator_workflow import create_policy_rule

_RULE_MODELS = {
    WIZARD_RULE_KIND_PROTECTION: StreamProtectionRule,
    WIZARD_RULE_KIND_POLICY: StreamPolicyRule,
    WIZARD_RULE_KIND_CLASSIFICATION: StreamClassificationRule,
}


class WizardRulesOwnershipError(Exception):
    """The Stream has rules the wizard did not write."""

    def __init__(self, foreign: dict[str, int]) -> None:
        self.foreign = foreign
        parts = ", ".join(f"{kind} {count}" for kind, count in foreign.items() if count)
        super().__init__(
            "the Stream has data-protection rules that were not created by the Stream Wizard "
            f"({parts}); they were left unchanged and nothing was replaced"
        )


@dataclass
class WizardRulesReplaceResult:
    removed: dict[str, int] = field(default_factory=dict)
    created: dict[str, int] = field(default_factory=dict)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    rule_ids: dict[str, list[int]] = field(default_factory=dict)


def _existing_ids(db: Session, stream_id: int) -> dict[str, set[int]]:
    out: dict[str, set[int]] = {}
    for kind, model in _RULE_MODELS.items():
        out[kind] = set(db.execute(select(model.id).where(model.stream_id == stream_id)).scalars())
    return out


def wizard_owned_rule_ids(db: Session, stream_id: int) -> dict[str, set[int]]:
    """Rules of one Stream that the Stream editor may change, by rule kind."""

    out: dict[str, set[int]] = {kind: set() for kind in _RULE_MODELS}
    rows = db.execute(
        select(StreamWizardRuleOwner.rule_kind, StreamWizardRuleOwner.rule_id).where(
            StreamWizardRuleOwner.stream_id == stream_id
        )
    ).all()
    for kind, rule_id in rows:
        if kind in out:
            out[kind].add(int(rule_id))
    out[WIZARD_RULE_KIND_PROTECTION].update(
        db.execute(
            select(StreamProtectionRule.id).where(
                StreamProtectionRule.stream_id == stream_id,
                StreamProtectionRule.source_finding_id.is_not(None),
            )
        ).scalars()
    )
    return out


def replace_wizard_data_protection_rules(
    db: Session,
    *,
    stream_id: int,
    protection_rules: list[dict[str, Any]],
    policy_rules: list[dict[str, Any]],
    classification_rules: list[dict[str, Any]],
    actor_username: str,
) -> WizardRulesReplaceResult:
    """Replace the wizard-owned rules of one Stream. The caller commits or rolls back.

    The delete and the inserts share one transaction, so a run of a running Stream
    reads either the old rule set or the new one, never a mix.
    """

    existing = _existing_ids(db, stream_id)
    owned = wizard_owned_rule_ids(db, stream_id)
    foreign = {kind: len(existing[kind] - owned[kind]) for kind in _RULE_MODELS}
    if any(foreign.values()):
        raise WizardRulesOwnershipError(foreign)

    result = WizardRulesReplaceResult()
    for kind, model in _RULE_MODELS.items():
        ids = existing[kind]
        result.removed[kind] = len(ids)
        if ids:
            db.query(model).filter(model.stream_id == stream_id, model.id.in_(ids)).delete(
                synchronize_session=False
            )
    db.query(StreamWizardRuleOwner).filter(StreamWizardRuleOwner.stream_id == stream_id).delete(
        synchronize_session=False
    )
    db.flush()

    protection, created, updated, skipped = upsert_protection_rules_direct_bulk(
        db,
        stream_id=stream_id,
        rules=protection_rules,
        actor_username=actor_username,
    )
    result.skipped = skipped
    result.created[WIZARD_RULE_KIND_PROTECTION] = created + updated
    result.rule_ids[WIZARD_RULE_KIND_PROTECTION] = [int(r.id) for r in protection]

    policy_ids: list[int] = []
    for item in policy_rules:
        rule = create_policy_rule(
            db,
            stream_id=stream_id,
            name=str(item["name"]),
            enabled=bool(item.get("enabled", True)),
            condition_json=dict(item["condition_json"]),
            action_type=str(item["action_type"]),
        )
        policy_ids.append(int(rule.id))
    result.created[WIZARD_RULE_KIND_POLICY] = len(policy_ids)
    result.rule_ids[WIZARD_RULE_KIND_POLICY] = policy_ids

    classification_ids: list[int] = []
    for item in classification_rules:
        rule = create_classification_rule(
            db,
            stream_id=stream_id,
            name=str(item["name"]),
            enabled=bool(item.get("enabled", True)),
            condition_json=dict(item["condition_json"]),
            classification_level=str(item["classification_level"]),
        )
        classification_ids.append(int(rule.id))
    result.created[WIZARD_RULE_KIND_CLASSIFICATION] = len(classification_ids)
    result.rule_ids[WIZARD_RULE_KIND_CLASSIFICATION] = classification_ids

    for kind, ids in result.rule_ids.items():
        for rule_id in ids:
            db.add(StreamWizardRuleOwner(stream_id=stream_id, rule_kind=kind, rule_id=rule_id))
    db.flush()
    return result
