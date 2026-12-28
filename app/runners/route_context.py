"""M13.1/M13.2/M13.3 — Route and shared batch runtime context contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from app.protection.engine import ProtectBatchResult
from app.route_protection.config import RouteProtectionConfig
from app.route_classification.config import RouteClassificationConfig, RouteClassificationResult
from app.route_policy.config import RoutePolicyConfig, RoutePolicyResult
from app.route_delivery.config import RouteDeliveryResult


def dual_read(route_value: Any, stream_value: Any) -> Any:
    """Route configuration first; fall back to stream configuration."""

    if route_value is None:
        return stream_value
    if isinstance(route_value, (dict, list, str, bytes)) and not route_value:
        return stream_value
    return route_value


TransformSource = Literal["route", "stream"]


@dataclass(frozen=True, slots=True)
class RouteTransformConfig:
    """Effective mapping + enrichment bundle for one route execution."""

    field_mappings: dict[str, Any]
    enrichment: dict[str, Any]
    override_policy: str
    mapping_source: TransformSource
    enrichment_source: TransformSource

    @property
    def fallback_used(self) -> bool:
        return self.mapping_source == "stream" or self.enrichment_source == "stream"


@dataclass(slots=True)
class RouteEffectiveConfig:
    """Dual-read resolved configuration attached to RouteRuntimeContext."""

    transform: RouteTransformConfig | None = None
    protection: RouteProtectionConfig | None = None
    classification: RouteClassificationConfig | None = None
    policy: RoutePolicyConfig | None = None


@dataclass(slots=True)
class RouteProcessingState:
    """Mutable per-batch route processing state."""

    current_events: list[dict[str, Any]] = field(default_factory=list)
    stage_timeline: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    classification_result: RouteClassificationResult | None = None
    policy_result: RoutePolicyResult | None = None
    # Set when the Route overrides the shared Transform (own output evaluated).
    schema_drift_policy_result: Any = None
    # Where this Route's Transform put each field (app.protection.follow.FieldFollower).
    field_follower: Any = None


@dataclass(slots=True)
class RouteRuntimeContext:
    """Per-route processing context (spec 091 §7)."""

    route_id: int
    stream_id: int
    destination_id: int
    route_name: str
    route_type: str
    formatter: dict[str, Any]
    delivery_policy: str
    rate_limit: dict[str, Any]
    metadata: dict[str, Any]
    effective_config: RouteEffectiveConfig
    enabled: bool = True
    processing_state: RouteProcessingState = field(default_factory=RouteProcessingState)
    shared_batch_ref: SharedBatchContext | None = None
    processing_ready: bool = True
    readiness_reasons: list[str] = field(default_factory=list)


def _ephemeral_rules(drift_result: Any) -> list[Any]:
    rules = getattr(drift_result, "ephemeral_protection_rules", None)
    return list(rules) if rules else []


@dataclass(slots=True)
class SharedBatchContext:
    """Stream-scoped shared phase output consumed by route processing (spec 091 §8)."""

    stream_id: int
    batch_id: str
    event_root: str | None
    union_schema: list[Any]
    extracted_events: list[dict[str, Any]]
    schema_observation: dict[str, Any]
    sensitive_detection_result: Any
    checkpoint_cursor_before: dict[str, Any] | None
    shared_runtime_data: dict[str, Any]
    fetch_metadata: dict[str, Any] | None = None
    schema_drift_policy_result: Any = None
    # Evaluates the drift policy on the output of a Route that overrides the shared
    # Transform: (route_id, transform config, transformed events) -> policy result.
    route_drift_policy_evaluator: Any = None
    route_drift_policy_cache: dict[str, Any] = field(default_factory=dict)
    # The batch after the shared Transform, and its mapping: a protection rule names its field
    # there, also for a Route with its own Transform.
    shared_transform_events: list[dict[str, Any]] | None = None
    shared_field_mappings: dict[str, Any] = field(default_factory=dict)
    # One per distinct Transform of the batch (app.protection.follow.FieldFollower).
    field_followers: dict[str, Any] = field(default_factory=dict)
    # Batch-local reuse of identical mapping+enrichment results across routes.
    # Lifetime is this SharedBatchContext only (never cross-run / cross-stream).
    transform_result_cache: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    transform_execution_count: int = 0
    # Batch-local reuse of identical protect_batch results across routes that share
    # the same transform input + effective protection config. Cached events are
    # canonical copies; each route must receive a route-local deep copy.
    protection_result_cache: dict[str, ProtectBatchResult] = field(default_factory=dict)
    protection_execution_count: int = 0

    @property
    def ephemeral_auto_protect_rules(self) -> list[Any]:
        return _ephemeral_rules(self.schema_drift_policy_result)

    def drift_policy_result_for(self, route_ctx: RouteRuntimeContext) -> Any:
        """Route-output result when the Route overrides the Transform, else the shared one."""

        own = route_ctx.processing_state.schema_drift_policy_result
        return own if own is not None else self.schema_drift_policy_result

    def ephemeral_rules_for(self, route_ctx: RouteRuntimeContext) -> list[Any]:
        return _ephemeral_rules(self.drift_policy_result_for(route_ctx))

    @property
    def events(self) -> list[dict[str, Any]]:
        """Backward-compatible alias for pre-M13.2 callers."""

        return self.extracted_events

    @property
    def observed_schema(self) -> dict[str, Any]:
        observed = self.schema_observation.get("observed_schema")
        return dict(observed) if isinstance(observed, dict) else {}


@dataclass(frozen=True, slots=True)
class RouteProcessingMetrics:
    """Route loop observability."""

    route_count: int
    route_context_build_time_ms: int
    route_transform_count: int = 0
    route_transform_duration_ms: int = 0
    route_transform_fallback_count: int = 0
    route_protection_count: int = 0
    route_protection_duration_ms: int = 0
    route_auto_protect_count: int = 0
    route_classification_count: int = 0
    route_classification_duration_ms: int = 0
    route_classification_override_count: int = 0
    route_policy_count: int = 0
    route_policy_duration_ms: int = 0
    route_policy_allow_count: int = 0
    route_policy_audit_count: int = 0
    route_policy_block_count: int = 0
    route_policy_review_count: int = 0
    route_policy_quarantine_count: int = 0
    route_delivery_attempt_count: int = 0
    route_delivery_success_count: int = 0
    route_delivery_failure_count: int = 0
    route_delivery_blocked_count: int = 0
    route_delivery_review_count: int = 0
    route_delivery_quarantine_count: int = 0
    route_delivery_duration_ms: int = 0

    @property
    def route_policy_blocked_count(self) -> int:
        """Compatibility name used by the M13.5 policy observability contract."""

        return self.route_policy_block_count


@dataclass(slots=True)
class RouteStageResult:
    """Result of a single route pipeline invocation."""

    route_id: int
    events: list[dict[str, Any]] = field(default_factory=list)
    # Pre-protection transformed events for checkpoint (delivery may be masked).
    checkpoint_events: list[dict[str, Any]] = field(default_factory=list)
    modified: bool = False
    stage_timeline: list[dict[str, Any]] = field(default_factory=list)
    protection_duration_ms: int = 0
    auto_protect_count: int = 0
    classification_result: RouteClassificationResult | None = None
    classification_duration_ms: int = 0
    policy_result: RoutePolicyResult | None = None
    policy_duration_ms: int = 0
    delivery_allowed: bool = True
    delivery_result: RouteDeliveryResult | None = None
    delivery_duration_ms: int = 0


@dataclass(slots=True)
class RoutePipelineResult:
    """Aggregate output from the per-route pipeline loop."""

    stage_results: list[RouteStageResult]
    metrics: RouteProcessingMetrics
    # Pre-protection events for checkpoint cursor fields (may retain raw values).
    checkpoint_reference_events: list[dict[str, Any]] = field(default_factory=list)
    # Post-protection delivery payloads for dynamic routing / additive fan-out.
    delivery_reference_events: list[dict[str, Any]] = field(default_factory=list)
