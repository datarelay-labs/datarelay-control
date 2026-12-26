"""Delivery behavior belongs to one field (BFS F-1802)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from app.protection.policy_engine import evaluate_injected_policy_batch
from app.protection.policy_schemas import PolicyConditionJson
from app.route_policy.field_presence import field_sources, present_governed_paths
from app.route_policy.stage import route_policy_stage
from app.runners.route_context import (
    RouteEffectiveConfig,
    RouteRuntimeContext,
    RouteTransformConfig,
)
from app.runners.route_context_builder import build_shared_batch_context
from app.sensitive_detection.context import SensitiveDetectionContext

DOB_RULE = SimpleNamespace(
    id=1,
    name="Wizard: personal data delivery ($.dob)",
    enabled=True,
    condition_json={"sensitivity_class": "pii", "field_paths": ["$.dob"]},
    action_type="quarantine",
)
AUDIT_RULE = SimpleNamespace(
    id=2,
    name="Wizard: personal data delivery",
    enabled=True,
    condition_json={"sensitivity_class": "pii"},
    action_type="audit_only",
)
GOVERNANCE = [
    {"field_path": "$.dob", "default_delivery_behavior": "quarantine", "enabled": True},
    {"field_path": "$.email", "default_delivery_behavior": "continue", "enabled": True},
]


def _decide(
    event: dict[str, Any],
    *,
    extracted: dict[str, Any] | None = None,
    findings: list[str] = ("$.email",),
    overrides: list[dict[str, Any]] | None = None,
    policy_rules: list[Any] | None = None,
    governance: list[dict[str, Any]] | None = None,
    mappings: dict[str, Any] | None = None,
    finding_type: str = "string",
) -> str:
    source_event = extracted if extracted is not None else event
    hits = [
        {"field_path": path, "sensitivity_class": "pii", "detection_method": "field_name", "matched_rule": "x",
         "inferred_type": finding_type}
        for path in findings
        if path[2:] in source_event
    ]
    shared = build_shared_batch_context(
        stream_id=1,
        batch_id="b",
        runtime_stream={"id": 1, "field_mappings": mappings or {}, "enrichment": {}},
        extracted_events=[source_event],
        sensitive_detection_result=SensitiveDetectionContext(
            stream_id=1,
            events=[source_event],
            findings=hits,
            findings_by_event={0: hits},
            finding_classes={"pii"} if hits else set(),
            field_hits=hits,
            detected_at=datetime.now(timezone.utc),
        ),
    )
    route = RouteRuntimeContext(
        route_id=7,
        stream_id=1,
        destination_id=3,
        route_name="r",
        route_type="WEBHOOK_POST",
        formatter={},
        delivery_policy={},
        rate_limit={},
        metadata={},
        effective_config=RouteEffectiveConfig(
            transform=RouteTransformConfig(
                field_mappings=mappings or {},
                enrichment={},
                override_policy="inherit",
                mapping_source="stream",
                enrichment_source="stream",
            )
        ),
        enabled=True,
    )
    route.processing_state.current_events = [event]
    _, result, _ = route_policy_stage(
        route,
        shared,
        preview_only=True,
        stream_policy_rules=[DOB_RULE, AUDIT_RULE] if policy_rules is None else policy_rules,
        route_overrides=overrides or [],
        governance_rules=GOVERNANCE if governance is None else governance,
    )
    return result.decision


def test_quarantine_holds_only_events_with_its_field() -> None:
    assert _decide({"id": 1, "email": "a@b.c"}) == "audit"
    assert _decide({"id": 1}) == "allow"
    assert _decide({"id": 1, "dob": "1990-01-01"}) == "quarantine"
    assert _decide({"id": 1, "email": "a@b.c", "dob": "1990-01-01"}) == "quarantine"


def test_a_mapped_field_without_a_value_is_not_present() -> None:
    """The Mapping writes null for a missing source field and the detector reports it (BFS F-1901)."""

    mappings = {"id": "$.id", "dob": "$.person.birth"}
    null_dob = {"id": 1, "dob": None}
    assert _decide(null_dob, extracted={"id": 1}, mappings=mappings) == "allow"
    block = [{"route_id": 7, "field_path": "$.dob", "delivery_behavior": "block", "enabled": True}]
    assert _decide(null_dob, extracted={"id": 1}, mappings=mappings, overrides=block) == "allow"
    filled = {"id": 1, "person": {"birth": "1990-01-01"}}
    assert _decide({"id": 1, "dob": "1990-01-01"}, extracted=filled, mappings=mappings) == "quarantine"
    # Protection removed the value from this Route's event; the source still has it.
    assert _decide(null_dob, extracted=filled, mappings=mappings) == "quarantine"

    null_finding = [{"field_path": "$.dob", "sensitivity_class": "pii", "inferred_type": "null"}]
    args = {"extracted_events": [{"id": 1}], "route_events": [null_dob], "sources": []}
    assert present_governed_paths(["$.dob"], findings=null_finding, **args) == set()
    assert present_governed_paths(["$.dob"], findings=[{**null_finding[0], "inferred_type": "string"}], **args)


def test_a_finding_on_a_null_value_does_not_match_the_rule_of_its_field() -> None:
    event = {"id": 1, "dob": None}
    assert _decide(event, findings=["$.dob"], governance=[], finding_type="null") == "allow"
    assert _decide({"id": 1, "dob": "1990-01-01"}, findings=["$.dob"], governance=[]) == "quarantine"


def test_array_items_count_when_one_has_a_value() -> None:
    args = {"findings": [], "route_events": [], "sources": []}
    events = [{"users": [{"email": None}, {"email": "a@b.c"}]}]
    assert present_governed_paths(["$.users[].email"], extracted_events=events, **args) == {"$.users[].email"}
    events = [{"users": [{"email": None}]}]
    assert present_governed_paths(["$.users[].email"], extracted_events=events, **args) == set()


def test_route_override_replaces_the_default_of_its_own_field_only() -> None:
    dob_continue = [{"route_id": 7, "field_path": "$.dob", "delivery_behavior": "continue", "enabled": True}]
    assert _decide({"dob": "1990-01-01"}, overrides=dob_continue) == "audit"
    other_route = [{"route_id": 8, "field_path": "$.dob", "delivery_behavior": "continue", "enabled": True}]
    assert _decide({"dob": "1990-01-01"}, overrides=other_route) == "quarantine"
    email_continue = [{"route_id": 7, "field_path": "$.email", "delivery_behavior": "continue", "enabled": True}]
    assert _decide({"email": "a@b.c", "dob": "1990-01-01"}, overrides=email_continue) == "quarantine"


@pytest.mark.parametrize("behavior", ["quarantine", "block"])
def test_route_override_gates_only_events_with_its_field(behavior: str) -> None:
    overrides = [{"route_id": 7, "field_path": "$.email", "delivery_behavior": behavior, "enabled": True}]
    assert _decide({"email": "a@b.c"}, overrides=overrides) == behavior
    assert _decide({"id": 1}, overrides=overrides) == "allow"


def test_route_wide_override_and_class_wide_rule_keep_their_meaning() -> None:
    route_wide = [{"route_id": 7, "field_path": None, "delivery_behavior": "block", "enabled": True}]
    assert _decide({"id": 1}, overrides=route_wide) == "block"
    class_wide = SimpleNamespace(**{**vars(AUDIT_RULE), "action_type": "quarantine"})
    assert _decide({"email": "a@b.c"}, policy_rules=[class_wide], governance=[]) == "quarantine"


def test_renamed_and_removed_fields_stay_governed() -> None:
    """Fail-open guard: the rule names the output field and the detector does not know the source name."""

    rule = SimpleNamespace(
        **{**vars(DOB_RULE), "condition_json": {"sensitivity_class": "pii", "field_paths": ["$.birth"]}}
    )
    governance = [{"field_path": "$.birth", "default_delivery_behavior": "quarantine", "enabled": True}]
    kwargs = {"extracted": {"x9": "1990-01-01"}, "policy_rules": [rule], "mappings": {"birth": "$.x9"}}
    assert _decide({"birth": "1990-01-01"}, governance=governance, **kwargs) == "quarantine"
    # "Remove" took the field out before the policy stage.
    assert _decide({"id": 1}, governance=governance, **kwargs) == "quarantine"
    assert _decide({"id": 1}, governance=[], **kwargs) == "quarantine"
    assert _decide({"id": 1}, governance=governance, **{**kwargs, "extracted": {"id": 1}}) == "allow"


def test_enrichment_field_without_a_source_counts_as_present() -> None:
    sources = field_sources(
        field_mappings={}, enrichment_json={"region": "static", "copy": {"source_field": "$.dob"}}
    )
    present = present_governed_paths(
        ["$.region", "$.copy", "$.other"],
        findings=[],
        extracted_events=[{"id": 1}],
        route_events=[{"id": 1}],
        sources=[sources],
    )
    assert present == {"$.region"}


def test_condition_with_field_paths_needs_class_and_field() -> None:
    findings = [{"field_path": "$.dob", "sensitivity_class": "secret"}, {"field_path": "$.x", "sensitivity_class": "pii"}]
    result = evaluate_injected_policy_batch(rules=[DOB_RULE], events=[{}], findings=findings)
    assert result.matched_policy_count == 0


def test_condition_schema_accepts_field_paths_only_with_a_class() -> None:
    PolicyConditionJson(sensitivity_class="pii", field_paths=["$.dob"])
    with pytest.raises(ValueError):
        PolicyConditionJson(classification_level="CONFIDENTIAL", field_paths=["$.dob"])
