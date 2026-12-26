"""API schemas for Stream protection endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

ProtectionMode = Literal["full_mask", "partial_mask", "hash", "tokenization", "drop_field"]
SensitivityClass = Literal["secret", "pii", "security_metadata"]
ResolveResolution = Literal["false_positive", "protection_applied"]


class ProtectionModeCounts(BaseModel):
    full_mask: int = 0
    partial_mask: int = 0
    hash: int = 0
    tokenization: int = 0


class ProtectionClassCounts(BaseModel):
    secret: int = 0
    pii: int = 0
    security_metadata: int = 0


class ProtectionRuleEntry(BaseModel):
    id: int
    stream_id: int
    field_path: str
    sensitivity_class: str
    protection_mode: str
    enabled: bool
    source_finding_id: int | None = None
    created_by: str
    created_at: datetime
    updated_at: datetime
    detection_method: str | None = None
    matched_rule: str | None = None


class StreamProtectionRulesResponse(BaseModel):
    stream_id: int
    protection_enabled: bool
    rules: list[ProtectionRuleEntry] = Field(default_factory=list)
    rule_count: int = 0


class StreamProtectionSummaryResponse(BaseModel):
    stream_id: int
    protection_enabled: bool
    enabled_rule_count: int = 0
    disabled_rule_count: int = 0
    by_mode: ProtectionModeCounts
    by_class: ProtectionClassCounts
    full_mask_count: int = 0
    partial_mask_count: int = 0
    hash_count: int = 0
    tokenization_count: int = 0
    vault_entry_count: int = 0
    total_rules: int = 0
    total_protected_events: int = 0
    total_protected_fields: int = 0
    last_protected_at: datetime | None = None
    protection_rules: int = 0
    protected_events: int = 0
    protected_fields: int = 0


class ProtectionRuleCreateRequest(BaseModel):
    field_path: str = Field(min_length=1, max_length=4096)
    sensitivity_class: SensitivityClass
    protection_mode: ProtectionMode
    source_finding_id: int
    enabled: bool = True


class ProtectionRuleDirectEntry(BaseModel):
    field_path: str = Field(min_length=1, max_length=4096)
    sensitivity_class: SensitivityClass
    protection_mode: ProtectionMode
    enabled: bool = True


class ProtectionRuleDirectBulkRequest(BaseModel):
    rules: list[ProtectionRuleDirectEntry] = Field(min_length=1, max_length=64)
    origin: Literal["wizard"] = "wizard"


class ProtectionRuleDirectSkipEntry(BaseModel):
    field_path: str
    reason: str
    existing_rule_id: int | None = None


class ProtectionRuleDirectBulkResponse(BaseModel):
    stream_id: int
    created: int = 0
    updated: int = 0
    skipped: list[ProtectionRuleDirectSkipEntry] = Field(default_factory=list)
    rules: list[ProtectionRuleEntry] = Field(default_factory=list)


class ProtectionRulePatchRequest(BaseModel):
    protection_mode: ProtectionMode | None = None
    enabled: bool | None = None
    sensitivity_class: SensitivityClass | None = None


class UnprotectedRouteRef(BaseModel):
    route_id: int
    name: str


class ProtectionRuleResponse(BaseModel):
    rule: ProtectionRuleEntry
    # True when an existing rule already protected the field: the finding was resolved
    # against that rule and no rule was created (BFS F-401).
    already_protected: bool = False
    # Enabled Routes with their own Protection settings that do not protect the field, so the
    # Stream rule does not reach them (BFS F-2401). Filled when a finding is resolved.
    unprotected_routes: list[UnprotectedRouteRef] = Field(default_factory=list)


class SensitiveFindingResolveRequest(BaseModel):
    resolution: ResolveResolution
    note: str | None = Field(default=None, max_length=2000)


class SensitiveFindingResolveResponse(BaseModel):
    id: int
    stream_id: int
    field_path: str
    sensitivity_class: str
    detection_method: str
    status: str
    resolution: str | None = None
    resolved_at: datetime | None = None
    resolved_by: str | None = None
    operator_note: str | None = None
    finding: dict[str, Any] | None = None


class IdentityVaultSummaryResponse(BaseModel):
    """GET /runtime/protection/vault/summary — global vault stats (read-only)."""

    vault_entries: int = 0
    stream_count: int = 0
    last_created_at: datetime | None = None


class WizardDataProtectionReplaceRequest(BaseModel):
    """Full set of wizard-owned Stream rules after a wizard save (empty lists clear them)."""

    protection_rules: list[ProtectionRuleDirectEntry] = Field(default_factory=list, max_length=64)
    policy_rules: list["PolicyRuleCreateRequest"] = Field(default_factory=list, max_length=64)
    classification_rules: list["ClassificationRuleCreateRequest"] = Field(default_factory=list, max_length=64)


class WizardDataProtectionReplaceResponse(BaseModel):
    stream_id: int
    removed: dict[str, int] = Field(default_factory=dict)
    created: dict[str, int] = Field(default_factory=dict)
    skipped: list[ProtectionRuleDirectSkipEntry] = Field(default_factory=list)
    rule_ids: dict[str, list[int]] = Field(default_factory=dict)


from app.classification.schemas import ClassificationRuleCreateRequest  # noqa: E402
from app.protection.policy_schemas import PolicyRuleCreateRequest  # noqa: E402

WizardDataProtectionReplaceRequest.model_rebuild()
