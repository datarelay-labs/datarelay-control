"""Schema Drift Policy orchestrator — compose existing engines only."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.protection.ephemeral import EphemeralProtectionRule
from app.protection.models import PROTECTION_MODE_DROP_FIELD, PROTECTION_MODE_FULL_MASK, PROTECTION_MODE_PARTIAL_MASK, POLICY_ACTION_QUARANTINE
from app.protection.follow import FieldFollower, canonical_field_path, covered_by, field_key
from app.protection.operator_workflow import load_enabled_rules
from app.protection.policy_engine import PolicyBatchResult, PolicyEvaluationItem
from app.sensitive_detection.models import (
    RESOLUTION_FALSE_POSITIVE,
    SENSITIVITY_CLASS_PII,
    SENSITIVITY_CLASS_SECRET,
    SENSITIVITY_CLASS_SECURITY_METADATA,
    StreamSensitiveFinding,
)
from app.schema_drift_policy.path_resolve import (
    PathResolveResult,
    build_protection_path_alias_map,
    collect_enriched_field_paths,
    path_exists_in_batch,
    resolve_protection_field_path,
)
from app.schema_drift_policy.schemas import SchemaDriftPolicyConfig, load_schema_drift_policy
from app.schema_observation.drift_detection import list_unresolved_field_drifts
from app.schema_observation.models import DRIFT_CATEGORY_FIELD_ADDED, DRIFT_STATUS_ACKNOWLEDGED
from app.sensitive_detection.context import SensitiveDetectionContext, detect_hits_for_all_events
from app.sensitive_detection.detection import sensitive_detection_enabled

logger = logging.getLogger(__name__)

SCHEMA_DRIFT_VIRTUAL_POLICY_ID = 0

_ACTION_STRENGTH = {
    "pass_through": 0,
    "drop_field": 1,
    "auto_protect": 1,
    "require_review": 2,
    "quarantine": 3,
}

LogFn = Callable[[dict[str, Any]], None]


@dataclass
class UnknownFieldMatch:
    extracted_path: str
    enriched_path: str
    drift_finding_id: int
    is_sensitive: bool
    sensitivity_class: str | None = None
    applied_policy: str = ""


@dataclass
class SchemaDriftPolicyResult:
    enabled: bool = False
    config: SchemaDriftPolicyConfig | None = None
    batch_action: str = "noop"
    unknown_fields: list[UnknownFieldMatch] = field(default_factory=list)
    unresolved_paths: list[str] = field(default_factory=list)
    should_quarantine: bool = False
    quarantine_policy_type: str | None = None
    review_fields: list[UnknownFieldMatch] = field(default_factory=list)
    ephemeral_protection_rules: list[EphemeralProtectionRule] = field(default_factory=list)


_AUTO_PROTECT_MODE_BY_CLASS = {
    SENSITIVITY_CLASS_SECRET: PROTECTION_MODE_FULL_MASK,
    SENSITIVITY_CLASS_PII: PROTECTION_MODE_PARTIAL_MASK,
    SENSITIVITY_CLASS_SECURITY_METADATA: PROTECTION_MODE_PARTIAL_MASK,
}


def auto_protect_mode_for_class(sensitivity_class: str | None) -> str:
    cls = str(sensitivity_class or "").strip()
    if not cls:
        return PROTECTION_MODE_PARTIAL_MASK
    return _AUTO_PROTECT_MODE_BY_CLASS.get(cls, PROTECTION_MODE_PARTIAL_MASK)


def schema_drift_policy_enabled() -> bool:
    return bool(settings.GDC_SCHEMA_DRIFT_POLICY_ENABLED)

def _sensitive_paths_from_context(context: SensitiveDetectionContext | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if context is None:
        return out
    for item in context.findings:
        if not isinstance(item, dict):
            continue
        path = str(item.get("field_path") or "").strip()
        if not path:
            continue
        sensitivity = str(item.get("sensitivity_class") or "").strip() or None
        out[path] = sensitivity or out.get(path) or ""
    return out


def _resolve_batch_action(
    *,
    normal_policy: str,
    sensitive_policy: str,
    has_normal: bool,
    has_sensitive: bool,
) -> str:
    actions: list[tuple[int, str, bool]] = []
    if has_normal:
        actions.append((_ACTION_STRENGTH.get(normal_policy, 0), normal_policy, False))
    if has_sensitive:
        actions.append((_ACTION_STRENGTH.get(sensitive_policy, 0), sensitive_policy, True))
    if not actions:
        return "noop"

    max_strength = max(item[0] for item in actions)
    strongest = [item for item in actions if item[0] == max_strength]
    if len(strongest) == 1:
        return strongest[0][1]
    sensitive_first = [item for item in strongest if item[2]]
    if sensitive_first:
        return sensitive_first[0][1]
    return strongest[0][1]


def _false_positive_paths(db: Session, stream_id: int) -> set[str]:
    """Fields an operator marked as not sensitive (Violations > False positive)."""

    if not hasattr(db, "execute"):
        return set()
    return {
        str(path).strip()
        for path in db.execute(
            select(StreamSensitiveFinding.field_path).where(
                StreamSensitiveFinding.stream_id == stream_id,
                StreamSensitiveFinding.resolution == RESOLUTION_FALSE_POSITIVE,
            )
        ).scalars()
    }


def _known_schema_paths(
    *,
    field_mappings: dict[str, Any] | None,
) -> set[str]:
    """Source paths the operator mapped, i.e. fields they reviewed when building the Stream.

    The observed-schema baseline is not used: it is learned from the first runtime
    batches and would itself absorb a new sensitive field after two runs.
    """

    known: set[str] = set()
    for source in (field_mappings or {}).values():
        if isinstance(source, str) and source.strip().startswith("$"):
            known.add(source.strip())
        elif isinstance(source, dict):
            for key in ("source", "source_path", "source_json_path", "path", "json_path"):
                value = source.get(key)
                if isinstance(value, str) and value.strip().startswith("$"):
                    known.add(value.strip())
    return known


def _audit_only_paths(
    stream_config_json: dict[str, Any] | None,
    runtime_paths: Any,
    alias_map: dict[str, str],
) -> set[str]:
    """Fields with an "Audit only" rule. No protection rule is stored for them (BFS F-1803)."""

    governance = (stream_config_json or {}).get("governance")
    if not isinstance(governance, dict) or not bool(governance.get("enabled", True)):
        return set()
    out: set[str] = set()
    for rule in governance.get("rules") or []:
        if not isinstance(rule, dict) or not bool(rule.get("enabled", True)):
            continue
        if str(rule.get("default_protection_action") or "").strip().lower() != "audit":
            continue
        path = str(rule.get("field_path") or "").strip()
        if not path:
            continue
        resolved = resolve_protection_field_path(path, runtime_paths, alias_map)
        out.add(resolved.resolved_path if resolved.ok else path)
    return out


def _delivered_sensitive_fields(
    detection_context: SensitiveDetectionContext | None,
    *,
    follower: FieldFollower,
    enriched_events: list[dict[str, Any]],
    transformed: bool,
) -> dict[str, tuple[str, str]]:
    """Delivered path -> (source path, class) of every sensitive field in the outgoing event.

    A field that was detected in the source event stays sensitive under another name, in a copy
    and in a list (BFS F-2818, F-2827). The Transform can also create a sensitive field, so its
    output is looked at too.
    """

    detected = _sensitive_paths_from_context(detection_context)
    out: dict[str, tuple[str, str]] = {}

    def _add(delivered: str, source: str, sensitivity_class: str) -> None:
        # A value built from several fields gets the strongest treatment.
        if delivered not in out or (sensitivity_class == SENSITIVITY_CLASS_SECRET != out[delivered][1]):
            out[delivered] = (source, sensitivity_class)

    followed = follower.follow_source(detected)
    for source, sensitivity_class in detected.items():
        for delivered in followed[source]:
            _add(delivered, source, sensitivity_class)
    if transformed and detection_context is not None and sensitive_detection_enabled():
        for hit in detect_hits_for_all_events(enriched_events):
            path = canonical_field_path(hit.get("field_path"))
            _add(path, path, str(hit.get("sensitivity_class") or ""))
    return {
        path: item for path, item in out.items() if path_exists_in_batch(enriched_events, path)
    }


def _early_sensitive_fields(
    delivered: dict[str, tuple[str, str]],
    *,
    sensitive_policy: str,
    field_mappings: dict[str, Any] | None,
    shared_field_mappings: dict[str, Any] | None,
    already: set[str],
    not_sensitive: set[str],
) -> list[UnknownFieldMatch]:
    """Sensitive fields without a confirmed drift finding.

    Drift findings need several observation runs, so the first events that carry a sensitive field
    would be delivered in clear whatever "Unknown Sensitive Field" says (BFS F-105, F-1312), and a
    restored Stream, which learns its fields again, would never get such a finding (F-2850).

    Auto Protect covers every sensitive field of the delivered event, mapped or not. The other
    policies stop or change the delivery, so they leave out the fields that the operator mapped.
    """

    known: set[str] = set()
    if sensitive_policy != "auto_protect":
        known = _known_schema_paths(field_mappings=field_mappings)
        known |= _known_schema_paths(field_mappings=shared_field_mappings)
        known = {field_key(path) for path in known}
    out: list[UnknownFieldMatch] = []
    for enriched_path, (source_path, sensitivity_class) in delivered.items():
        keys = {field_key(source_path), field_key(enriched_path)}
        if field_key(enriched_path) in already or keys & not_sensitive:
            continue
        if any(covered_by(key, known) for key in keys):
            continue
        out.append(
            UnknownFieldMatch(
                extracted_path=source_path,
                enriched_path=enriched_path,
                drift_finding_id=0,
                is_sensitive=True,
                sensitivity_class=sensitivity_class or None,
            )
        )
    return out


def apply_schema_drift_policy_to_batch(
    db: Session | None,
    *,
    stream_id: int,
    stream_config_json: dict[str, Any] | None,
    field_mappings: dict[str, Any] | None,
    enrichment_json: dict[str, Any] | None,
    enriched_events: list[dict[str, Any]],
    detection_context: SensitiveDetectionContext | None,
    log_fn: LogFn | None = None,
    shared_field_mappings: dict[str, Any] | None = None,
    follower: FieldFollower | None = None,
) -> SchemaDriftPolicyResult:
    """Evaluate schema drift policy for one enriched batch (post-sensitive detection).

    ``follower`` knows where the Transform put the source fields; without it the events that
    detection scanned count as the source.
    """

    config = load_schema_drift_policy(stream_config_json)
    result = SchemaDriftPolicyResult(enabled=schema_drift_policy_enabled(), config=config)
    if not result.enabled or db is None or not enriched_events:
        return result

    open_drifts = [
        row
        for row in list_unresolved_field_drifts(db, stream_id)
        if str(row.category) == DRIFT_CATEGORY_FIELD_ADDED
    ]
    early_sensitive = detection_context is not None
    if not open_drifts and not early_sensitive:
        return result

    if follower is None:
        follower = FieldFollower(
            source_events=list(getattr(detection_context, "events", None) or []),
            output_events=enriched_events,
            field_mappings=field_mappings,
            enrichment=enrichment_json,
        )
    runtime_paths = collect_enriched_field_paths(enriched_events)
    alias_map = build_protection_path_alias_map(
        field_mappings=field_mappings,
        enrichment_json=enrichment_json,
    )
    sensitive_by_path = dict(_sensitive_paths_from_context(detection_context))
    # Detection may have run on extracted events; also index findings by mapped output paths.
    for source_path, sensitivity_class in list(sensitive_by_path.items()):
        aliased = alias_map.get(source_path)
        if aliased and aliased not in sensitive_by_path:
            sensitive_by_path[aliased] = sensitivity_class
    delivered_sensitive = _delivered_sensitive_fields(
        detection_context,
        follower=follower,
        enriched_events=enriched_events,
        transformed=bool(field_mappings or enrichment_json),
    )
    for path, (_source, sensitivity_class) in delivered_sensitive.items():
        sensitive_by_path.setdefault(path, sensitivity_class)

    unknown_fields: list[UnknownFieldMatch] = []
    unresolved_paths: list[str] = []
    # A false-positive decision answers "is it sensitive": the field then follows the policy
    # for normal fields (BFS F-1402).
    not_sensitive = _false_positive_paths(db, stream_id) if sensitive_by_path else set()
    for paths in list(follower.follow_configured(not_sensitive).values()):
        not_sensitive |= set(paths)
    not_sensitive = {field_key(path) for path in not_sensitive}
    mapped_paths = _known_schema_paths(field_mappings=field_mappings)
    mapped_paths |= _known_schema_paths(field_mappings=shared_field_mappings)

    for drift in open_drifts:
        extracted_path = str(drift.field_path or "").strip()
        if not extracted_path:
            continue
        resolved = resolve_protection_field_path(extracted_path, runtime_paths, alias_map)
        if not resolved.ok:
            followed = follower.follow_source([extracted_path])[extracted_path]
            if followed:
                resolved = PathResolveResult(ok=True, resolved_path=followed[0])
        if not resolved.ok:
            unresolved_paths.append(extracted_path)
            if log_fn is not None:
                log_fn(
                    {
                        "stage": "schema_drift_policy_path_resolution_failed",
                        "stream_id": stream_id,
                        "extracted_path": extracted_path,
                        "field_path": extracted_path,
                        "policy_type": "path_resolution",
                        "sensitive": False,
                        "message": resolved.error,
                    }
                )
            continue

        enriched_path = resolved.resolved_path
        if not path_exists_in_batch(enriched_events, enriched_path):
            continue

        sensitivity_class = sensitive_by_path.get(enriched_path)
        is_sensitive = enriched_path in sensitive_by_path and not (
            {field_key(extracted_path), field_key(enriched_path)} & not_sensitive
        )
        if not is_sensitive:
            # A normal field is decided once the operator maps it, whatever the policy says, or
            # acknowledges it while it waits for review (BFS F-2734, F-2735). A sensitive field
            # keeps its policy until a protection rule or a false-positive decision covers it.
            if extracted_path in mapped_paths:
                continue
            if (
                config.unknown_normal_field_policy == "require_review"
                and str(drift.status) == DRIFT_STATUS_ACKNOWLEDGED
            ):
                continue
            sensitivity_class = None
        unknown_fields.append(
            UnknownFieldMatch(
                extracted_path=extracted_path,
                enriched_path=enriched_path,
                drift_finding_id=int(drift.id),
                is_sensitive=is_sensitive,
                sensitivity_class=sensitivity_class,
            )
        )

    if early_sensitive:
        unknown_fields.extend(
            _early_sensitive_fields(
                delivered_sensitive,
                sensitive_policy=config.unknown_sensitive_field_policy,
                field_mappings=field_mappings,
                shared_field_mappings=shared_field_mappings,
                already={field_key(item.enriched_path) for item in unknown_fields},
                not_sensitive=not_sensitive,
            )
        )

    # An enabled protection rule is the operator's decision about the field: later events follow
    # the rule instead of being held or changed again (BFS F-1402).
    if unknown_fields:
        decided = {str(rule.field_path) for rule in load_enabled_rules(db, stream_id)}
        decided |= _audit_only_paths(stream_config_json, runtime_paths, alias_map)
        decided = {field_key(path) for paths in follower.follow_configured(decided).values() for path in paths} | {
            field_key(path) for path in decided
        }
        unknown_fields = [item for item in unknown_fields if not covered_by(item.enriched_path, decided)]

    if not unknown_fields:
        result.unresolved_paths = unresolved_paths
        return result

    has_normal = any(not item.is_sensitive for item in unknown_fields)
    has_sensitive = any(item.is_sensitive for item in unknown_fields)
    batch_action = _resolve_batch_action(
        normal_policy=config.unknown_normal_field_policy,
        sensitive_policy=config.unknown_sensitive_field_policy,
        has_normal=has_normal,
        has_sensitive=has_sensitive,
    )
    result.batch_action = batch_action
    result.unknown_fields = unknown_fields
    result.unresolved_paths = unresolved_paths

    for item in unknown_fields:
        raw_policy = (
            config.unknown_sensitive_field_policy
            if item.is_sensitive
            else config.unknown_normal_field_policy
        )
        item.applied_policy = raw_policy

    # Each new field follows its own policy. The batch action is only the strongest one: it
    # must not switch off the policy of another new field in the same events (BFS F-1323).
    modes: dict[str, str] = {}
    dropped_paths: list[str] = []
    for item in unknown_fields:
        if item.applied_policy not in ("auto_protect", "drop_field"):
            continue
        drop = item.applied_policy == "drop_field"
        protection_mode = PROTECTION_MODE_DROP_FIELD if drop else auto_protect_mode_for_class(item.sensitivity_class)
        result.ephemeral_protection_rules.append(
            EphemeralProtectionRule(
                stream_id=stream_id,
                field_path=item.enriched_path,
                protection_mode=protection_mode,
                sensitivity_class=item.sensitivity_class,
            )
        )
        if drop:
            dropped_paths.append(item.enriched_path)
        else:
            modes[item.enriched_path] = protection_mode
        if log_fn is None:
            continue
        payload = {
            "stage": "schema_drift_policy_drop_field_applied" if drop else "schema_drift_policy_auto_protect_applied",
            "stream_id": stream_id,
            "field_path": item.enriched_path,
            "extracted_path": item.extracted_path,
            "sensitivity_class": item.sensitivity_class,
            "drift_finding_id": item.drift_finding_id,
        }
        log_fn({**payload, "sensitive": item.is_sensitive} if drop else {**payload, "protection_mode": protection_mode})

    result.review_fields = [item for item in unknown_fields if item.applied_policy == "require_review"]
    quarantine_items = [item for item in unknown_fields if item.applied_policy == "quarantine"]
    if quarantine_items:
        dominant = next((item for item in quarantine_items if item.is_sensitive), quarantine_items[0])
        result.should_quarantine = True
        result.quarantine_policy_type = "unknown_sensitive" if dominant.is_sensitive else "unknown_normal"

    if log_fn is None:
        return result
    if modes:
        log_fn(
            {
                "stage": "schema_drift_policy",
                "stream_id": stream_id,
                "action": "auto_protect",
                "protected_paths": list(modes),
                "modes": modes,
            }
        )
    if dropped_paths:
        log_fn(
            {
                "stage": "schema_drift_policy",
                "stream_id": stream_id,
                "action": "drop_field",
                "dropped_paths": dropped_paths,
            }
        )
    for item in result.review_fields:
        log_fn(
            {
                "stage": "schema_drift_policy_review_required",
                "stream_id": stream_id,
                "field_path": item.enriched_path,
                "extracted_path": item.extracted_path,
                "policy_type": "unknown_sensitive" if item.is_sensitive else "unknown_normal",
                "configured_policy": item.applied_policy,
                "sensitive": item.is_sensitive,
                "sensitivity_class": item.sensitivity_class,
                "drift_finding_id": item.drift_finding_id,
            }
        )
    if quarantine_items:
        log_fn(
            {
                "stage": "schema_drift_policy",
                "stream_id": stream_id,
                "action": "quarantine",
                "policy_type": result.quarantine_policy_type,
                "field_paths": [item.enriched_path for item in quarantine_items],
                "drift_finding_ids": [item.drift_finding_id for item in quarantine_items],
            }
        )
    if batch_action == "pass_through":
        log_fn(
            {
                "stage": "schema_drift_policy",
                "stream_id": stream_id,
                "action": "pass_through",
                "unknown_normal_paths": [item.enriched_path for item in unknown_fields if not item.is_sensitive],
                "unknown_sensitive_paths": [item.enriched_path for item in unknown_fields if item.is_sensitive],
            }
        )
    return result


def held_new_fields(drift_result: Any | None) -> list[dict[str, Any]]:
    """New fields an operator has to decide about, for the quarantine record (BFS F-1324)."""

    return [
        {
            "field_path": item.enriched_path,
            "source_path": item.extracted_path,
            "sensitive": bool(item.is_sensitive),
            "policy": item.applied_policy,
        }
        for item in (getattr(drift_result, "unknown_fields", None) or [])
        if item.applied_policy in ("require_review", "quarantine")
    ]


def _route_scoped_log_fn(log_fn: LogFn | None, route_id: int) -> LogFn | None:
    if log_fn is None:
        return None

    def _log(payload: dict[str, Any]) -> None:
        stage = str(payload.get("stage") or "")
        if stage == "schema_drift_policy_auto_protect_applied":
            # The Route protection stage reports the rules it really applies.
            return
        if stage == "schema_drift_policy_path_resolution_failed" and not str(
            payload.get("message") or ""
        ).startswith("Ambiguous"):
            # The Route's own Transform removes the field, so nothing is left to protect.
            return
        log_fn({**payload, "route_id": route_id})

    return _log


def _merge_route_result(
    shared: SchemaDriftPolicyResult | None,
    route: SchemaDriftPolicyResult,
) -> SchemaDriftPolicyResult:
    """Add what only the Route output shows; never weaken the shared decision."""

    if shared is None:
        return route
    if not route.unknown_fields:
        return shared
    seen = {item.enriched_path for item in shared.unknown_fields}
    rule_paths = {rule.field_path for rule in shared.ephemeral_protection_rules}
    review_paths = {item.enriched_path for item in shared.review_fields}
    stronger = _ACTION_STRENGTH.get(route.batch_action, -1) > _ACTION_STRENGTH.get(shared.batch_action, -1)
    return SchemaDriftPolicyResult(
        enabled=shared.enabled or route.enabled,
        config=shared.config or route.config,
        batch_action=route.batch_action if stronger else shared.batch_action,
        unknown_fields=[
            *shared.unknown_fields,
            *(item for item in route.unknown_fields if item.enriched_path not in seen),
        ],
        unresolved_paths=list(shared.unresolved_paths),
        should_quarantine=shared.should_quarantine or route.should_quarantine,
        quarantine_policy_type=shared.quarantine_policy_type or route.quarantine_policy_type,
        review_fields=[
            *shared.review_fields,
            *(item for item in route.review_fields if item.enriched_path not in review_paths),
        ],
        ephemeral_protection_rules=[
            *shared.ephemeral_protection_rules,
            *(rule for rule in route.ephemeral_protection_rules if rule.field_path not in rule_paths),
        ],
    )


def apply_schema_drift_policy_to_route_output(
    db: Session | None,
    *,
    stream_id: int,
    route_id: int,
    stream_config_json: dict[str, Any] | None,
    shared_field_mappings: dict[str, Any] | None,
    route_field_mappings: dict[str, Any] | None,
    route_enrichment_json: dict[str, Any] | None,
    route_events: list[dict[str, Any]],
    detection_context: SensitiveDetectionContext | None,
    shared_result: SchemaDriftPolicyResult | None,
    log_fn: LogFn | None = None,
    follower: FieldFollower | None = None,
) -> SchemaDriftPolicyResult | None:
    """Evaluate the Stream's policy on the output of a Route that overrides the Transform.

    The shared phase only sees the shared Transform output. A field which that output
    drops or renames can still be present in the Route's own output (BFS F-1001).
    """

    route_result = apply_schema_drift_policy_to_batch(
        db,
        stream_id=stream_id,
        stream_config_json=stream_config_json,
        field_mappings=route_field_mappings,
        enrichment_json=route_enrichment_json,
        enriched_events=route_events,
        detection_context=detection_context,
        log_fn=_route_scoped_log_fn(log_fn, route_id),
        shared_field_mappings=shared_field_mappings,
        follower=follower,
    )
    return _merge_route_result(shared_result, route_result)


def merge_schema_drift_quarantine(
    policy_result: PolicyBatchResult,
    *,
    policy_type: str,
    field_paths: list[str],
) -> PolicyBatchResult:
    """Inject virtual quarantine evaluation for existing policy quarantine path."""

    if not field_paths:
        return policy_result
    virtual = PolicyEvaluationItem(
        policy_id=SCHEMA_DRIFT_VIRTUAL_POLICY_ID,
        matched=True,
        policy_name=f"schema_drift:{policy_type}",
        action_type=POLICY_ACTION_QUARANTINE,
    )
    policy_result.evaluations.append(virtual)
    policy_result.matched_policies.append({"name": virtual.policy_name})
    policy_result.matched_policy_count = len(
        [item for item in policy_result.evaluations if item.matched]
    )
    return policy_result
