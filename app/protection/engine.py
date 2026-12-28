"""Path-targeted protection engine for enriched event batches.

Payload processing (path selection, full/partial masking, keyed hashing,
tokenization substitution and field drop) runs in the Rust data plane
(``drc-protect``), one boundary crossing per batch. The control plane keeps
rule selection, HMAC key derivation and the identity vault (token lookup and
allocation in the database).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.protection.models import PROTECTION_MODE_TOKENIZATION, StreamProtectionRule
from app.runtime.copy_utils import copy_event_dict
from app.runtime.dataplane import collect_tokenization_targets as _native_collect_tokenization_targets
from app.runtime.dataplane import parse_protection_path, protect_events


@dataclass
class ProtectionFieldWarning:
    field_path: str
    rule_id: int | None
    error_message: str

    def to_log_fields(self) -> dict[str, Any]:
        return {
            "field_path": self.field_path,
            "rule_id": self.rule_id,
            "error_message": self.error_message,
            "status": "FIELD_PROTECTION_WARNING",
        }


@dataclass
class ProtectBatchResult:
    events: list[dict[str, Any]]
    masked_field_applications: int = 0
    rules_applied: int = 0
    warning_count: int = 0
    warnings: list[ProtectionFieldWarning] = field(default_factory=list)
    duration_ms: int = 0
    tokenization_batch_items: int = 0
    tokenization_cache_hits: int = 0
    tokenization_created: int = 0


def protection_enabled() -> bool:
    return bool(settings.GDC_PROTECTION_ENABLED)


def parse_field_path_segments(field_path: str) -> list[str | int]:
    """Decode a definite Protection field path without losing escaped keys."""

    return parse_protection_path(str(field_path))


def _hmac_key_for_stream(stream_id: int) -> bytes:
    secret = str(settings.GDC_PROTECTION_HASH_SALT or "").encode("utf-8")
    if not secret:
        secret = b"gdc-protection-default-salt"
    return f"{stream_id}:".encode("utf-8") + secret


def _rule_spec(rule: StreamProtectionRule | Any) -> tuple[str, str, bytes, int | None]:
    """Resolved rule handed to the data plane: path, mode, HMAC key and rule id."""

    return (
        str(rule.field_path),
        str(rule.protection_mode),
        _hmac_key_for_stream(int(rule.stream_id)),
        int(getattr(rule, "id", 0) or 0) or None,
    )


def collect_tokenization_targets(
    events: list[dict[str, Any]],
    rules: list[StreamProtectionRule],
) -> list[dict[str, str]]:
    """Gather distinct tokenization values across a batch before vault lookup.

    Ambiguous legacy paths that Protection rejects on final Route output never
    get a token prefetched or minted.
    """

    specs = [
        (
            str(getattr(rule, "field_path", "")),
            str(getattr(rule, "protection_mode", "")),
            bool(getattr(rule, "enabled", True)),
        )
        for rule in rules
    ]
    if not any(enabled and mode == PROTECTION_MODE_TOKENIZATION for _, mode, enabled in specs):
        return []
    return _native_collect_tokenization_targets(events, specs)


def _warnings_from_native(raw: list[tuple[str, int | None, str]]) -> list[ProtectionFieldWarning]:
    return [
        ProtectionFieldWarning(field_path=field_path, rule_id=rule_id, error_message=message)
        for field_path, rule_id, message in raw
    ]


def _resolve_tokens(
    db: Session,
    *,
    stream_id: int,
    events: list[dict[str, Any]],
    rules: list[Any],
    targets: list[dict[str, str]] | None = None,
) -> tuple[dict[tuple[str, str], str] | None, Any]:
    """Look up / allocate identity vault tokens for every tokenization target of the batch."""

    if targets is None:
        targets = collect_tokenization_targets(events, rules)
    if not targets:
        return None, None
    from app.protection.identity_vault import get_or_create_tokens_batch

    return get_or_create_tokens_batch(db, stream_id=int(stream_id), items=targets)


def apply_rule_to_event(
    event: dict[str, Any],
    rule: StreamProtectionRule | Any,
    *,
    db: Session | None = None,
    token_map: dict[tuple[str, str], str] | None = None,
) -> tuple[int, ProtectionFieldWarning | None]:
    """Apply one rule to one event in place; returns ``(applied, warning)``."""

    if db is not None and token_map is None and str(rule.protection_mode) == PROTECTION_MODE_TOKENIZATION:
        token_map, _stats = _resolve_tokens(db, stream_id=int(rule.stream_id), events=[event], rules=[rule])
    protected, applied, raw_warnings = protect_events(
        [event],
        [_rule_spec(rule)],
        token_map=token_map,
        has_db=db is not None,
    )
    if isinstance(event, dict):
        event.clear()
        event.update(protected[0])
    warnings = _warnings_from_native(raw_warnings)
    return applied, (warnings[0] if warnings else None)


def protect_batch(
    events: list[dict[str, Any]],
    rules: list[StreamProtectionRule],
    *,
    stream_id: int,
    db: Session | None = None,
    ephemeral_rules: list[Any] | None = None,
    tokenization_targets: list[dict[str, str]] | None = None,
) -> ProtectBatchResult:
    """Protect a batch; events are copied, the input batch is never mutated.

    ``tokenization_targets`` may carry targets already collected from the same
    events for these rules plus ``ephemeral_rules`` (before de-duplication), so
    the payload is not scanned twice.
    """

    if not events:
        return ProtectBatchResult(events=[])

    enabled = [r for r in rules if bool(getattr(r, "enabled", True))]
    persisted_paths = {str(r.field_path) for r in enabled}
    extra = [
        r
        for r in (ephemeral_rules or [])
        if bool(getattr(r, "enabled", True)) and str(getattr(r, "field_path", "")) not in persisted_paths
    ]
    enabled = enabled + extra
    if not protection_enabled() or not enabled:
        return ProtectBatchResult(
            events=[copy_event_dict(ev) if isinstance(ev, dict) else ev for ev in events]
        )

    started = time.monotonic()
    token_map: dict[tuple[str, str], str] | None = None
    token_batch_items = 0
    token_cache_hits = 0
    token_created = 0

    tokenization_rules = [
        r
        for r in enabled
        if str(getattr(r, "protection_mode", "")) == PROTECTION_MODE_TOKENIZATION
    ]
    if db is not None and tokenization_rules:
        if tokenization_targets is not None:
            # Ephemeral rules shadowed by a persisted rule on the same path never mint tokens.
            token_paths = {str(rule.field_path) for rule in tokenization_rules}
            tokenization_targets = [t for t in tokenization_targets if t["field_path"] in token_paths]
        token_map, token_stats = _resolve_tokens(
            db,
            stream_id=int(stream_id),
            events=events,
            rules=tokenization_rules,
            targets=tokenization_targets,
        )
        if token_stats is not None:
            token_batch_items = token_stats.batch_items
            token_cache_hits = token_stats.cache_hits
            token_created = token_stats.created

    out_events, masked_total, raw_warnings = protect_events(
        events,
        [_rule_spec(rule) for rule in enabled],
        token_map=token_map,
        has_db=db is not None,
    )
    warnings = _warnings_from_native(raw_warnings)

    duration_ms = max(0, int((time.monotonic() - started) * 1000))
    return ProtectBatchResult(
        events=out_events,
        masked_field_applications=masked_total,
        rules_applied=len(enabled),
        warning_count=len(warnings),
        warnings=warnings,
        duration_ms=duration_ms,
        tokenization_batch_items=token_batch_items,
        tokenization_cache_hits=token_cache_hits,
        tokenization_created=token_created,
    )
