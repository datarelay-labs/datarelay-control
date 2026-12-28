"""Export, import apply, and clone orchestration (administrative DB writes only — not StreamRunner)."""

from __future__ import annotations

import secrets
from copy import deepcopy
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.backup.export_builder import (
    ExportNotMaskedError,
    build_connector_export,
    build_stream_export,
    build_workspace_export,
)
from app.backup.secret_reentry import collect_secret_reentry
from app.backup.stream_rules import add_stream_rules, stream_rule_rows
from app.backup.import_validator import ValidationOutcome, preview_token_for, validate_import_bundle
from app.backup.name_conflicts import (
    existing_name_index,
    find_name_conflicts,
    import_connector_name,
    import_destination_name,
    import_stream_name,
    normalize_name,
    unique_name,
)
from app.backup.schemas import (
    ImportApplyEntityIds,
    ImportApplyRequest,
    ImportApplyResponse,
    ImportSecretReentry,
    ImportClassificationSummary,
    ImportNameConflict,
    ImportPreviewConflict,
    ImportPreviewFinding,
    ImportPreviewResponse,
    ImportPreviewWarning,
    ImportRenamedEntity,
    ImportSkippedEntity,
    PreviewEntityCounts,
)
from app.checkpoints.models import Checkpoint
from app.connectors.models import Connector
from app.destinations.models import Destination
from app.enrichments.models import Enrichment
from app.mappings.models import Mapping
from app.platform_admin.models import PlatformAuditEvent
from app.route_classification.models import RouteClassificationRule
from app.route_policy.models import RoutePolicyRule
from app.route_protection.models import RouteProtectionRule
from app.route_transform.models import RouteEnrichment, RouteMapping
from app.routes.models import Route
from app.sources.models import Source
from app.platform_admin import journal
from app.runners.webhook_receiver import WEBHOOK_SOURCE_TYPES
from app.security.secrets import restore_stripped_secrets
from app.streams.models import Stream

_IMPORT_APPLY_OPERATION_ACTION = "IMPORT_APPLY_OPERATION"
_SUPPORTED_IMPORT_MODES = frozenset({"additive", "clone"})


def require_supported_import_mode(mode: str) -> str:
    """Fail closed for retired or unknown import modes (never reinterpret as additive)."""

    normalized = str(mode or "").strip()
    if normalized == "full_restore":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error_code": "FULL_RESTORE_RETIRED",
                "message": (
                    "mode=full_restore is retired. JSON workspace import supports additive and clone only. "
                    "Use PostgreSQL backup/restore for database disaster recovery "
                    "(docs/admin/backup-restore.md)."
                ),
            },
        )
    if normalized not in _SUPPORTED_IMPORT_MODES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error_code": "IMPORT_MODE_UNSUPPORTED",
                "message": f"Unsupported import mode {normalized!r}. Allowed: additive, clone.",
            },
        )
    return normalized


# Auth-check state belongs to the connector it was measured on: a created copy has not been tested (E-125).
_AUTH_CHECK_STATE_KEYS = frozenset({"last_auth_check_at", "last_auth_check_status", "last_auth_error"})


def _reset_imported_operational_state(config: dict[str, Any]) -> dict[str, Any]:
    cfg = dict(config)
    op = cfg.get("operational")
    if isinstance(op, dict):
        cfg["operational"] = {k: v for k, v in op.items() if k not in _AUTH_CHECK_STATE_KEYS}
    return cfg


def _acquire_import_name_gate_lock(db: Session) -> None:
    """Serialize import applies so two concurrent applies cannot both pass the name-conflict gate."""

    bind = db.get_bind()
    dialect = getattr(getattr(bind, "dialect", None), "name", "") or ""
    if dialect != "postgresql":
        return
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"), {"lock_key": "import_apply_name_gate"})


def _unused_receiver_key(db: Session, exported: Any) -> str:
    """The key of an older export when it is still free, otherwise a new one.

    Exports do not carry the key (it is a secret in the webhook URL). Two receivers with the same key would
    also compete for the same requests: only the older one gets them.
    """

    key = str(exported or "").strip()
    if key:
        taken = db.query(Source.id).filter(Source.config_json["receiver_key"].as_string() == key).first()
        if taken is None:
            return key
    return secrets.token_urlsafe(24)


def _strip_mask_placeholders(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_mask_placeholders(v) for k, v in value.items() if v != "********"}
    if isinstance(value, list):
        return [_strip_mask_placeholders(v) for v in value if v != "********"]
    return value


def _normalize_idempotency_key(raw: str | None) -> str | None:
    if raw is None:
        return None
    key = str(raw).strip()
    if not key:
        return None
    if len(key) > 128:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error_code": "IMPORT_IDEMPOTENCY_KEY_INVALID",
                "message": "idempotency_key must be 1..128 characters.",
            },
        )
    return key


def _acquire_import_apply_idempotency_lock(db: Session, idempotency_key: str) -> None:
    """Serialize concurrent apply retries for the same operation key within a transaction."""

    bind = db.get_bind()
    dialect = getattr(getattr(bind, "dialect", None), "name", "") or ""
    if dialect != "postgresql":
        return
    lock_key = f"import_apply_idempotency:{idempotency_key}"
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"), {"lock_key": lock_key})


def _find_completed_import_apply(db: Session, idempotency_key: str) -> ImportApplyResponse | None:
    rows = (
        db.query(PlatformAuditEvent)
        .filter(PlatformAuditEvent.action == _IMPORT_APPLY_OPERATION_ACTION)
        .order_by(PlatformAuditEvent.id.desc())
        .limit(200)
        .all()
    )
    for row in rows:
        details = row.details_json if isinstance(row.details_json, dict) else {}
        if str(details.get("idempotency_key") or "") != idempotency_key:
            continue
        if str(details.get("status") or "") != "completed":
            continue
        response_payload = details.get("response")
        if not isinstance(response_payload, dict):
            continue
        try:
            replay = ImportApplyResponse.model_validate(response_payload)
        except Exception:
            continue
        return replay.model_copy(update={"idempotent_replay": True, "idempotency_key": idempotency_key})
    return None


def _record_import_apply_operation(
    db: Session,
    *,
    idempotency_key: str,
    mode: str,
    response: ImportApplyResponse,
    request: Any = None,
) -> None:
    journal.record_audit_event(
        db,
        action=_IMPORT_APPLY_OPERATION_ACTION,
        entity_type="IMPORT_APPLY",
        details={
            "idempotency_key": idempotency_key,
            "status": "completed",
            "mode": mode,
            "response": response.model_dump(mode="json"),
        },
        request=request,
    )


def preview_import(db: Session, bundle: dict[str, Any], mode: str, *, dry_run: bool = True) -> ImportPreviewResponse:
    mode = require_supported_import_mode(mode)
    if dry_run:
        nested = db.begin_nested()
        try:
            outcome = validate_import_bundle(db, bundle, mode=mode)
        finally:
            nested.rollback()
    else:
        outcome = validate_import_bundle(db, bundle, mode=mode)
    token = preview_token_for(bundle, mode)
    counts = PreviewEntityCounts(**{k: int(outcome.counts.get(k, 0)) for k in PreviewEntityCounts.model_fields})
    cs = outcome.classification_summary or {}
    classification = ImportClassificationSummary(
        safe_create=int(cs.get("safe_create", 0)),
        overwrite_candidate=int(cs.get("overwrite_candidate", 0)),
        blocked=int(cs.get("blocked", 0)),
    )
    finding_models: list[ImportPreviewFinding] = []
    for f in outcome.findings:
        if not isinstance(f, dict):
            continue
        cls = f.get("classification")
        if cls not in ("safe_create", "overwrite_candidate", "blocked"):
            continue
        finding_models.append(
            ImportPreviewFinding(
                classification=cls,
                entity_type=str(f.get("entity_type") or "unknown"),
                code=str(f.get("code") or "UNKNOWN"),
                message=str(f.get("message") or ""),
                details=f.get("details") if isinstance(f.get("details"), dict) else None,
            )
        )

    return ImportPreviewResponse(
        ok=outcome.ok,
        export_kind=outcome.export_kind,
        counts=counts,
        conflicts=[
            ImportPreviewConflict(code=str(c["code"]), message=str(c["message"]), details=c.get("details"))
            for c in outcome.conflicts
        ],
        warnings=[ImportPreviewWarning(code=str(w["code"]), message=str(w["message"])) for w in outcome.warnings],
        unsupported_items=list(outcome.unsupported),
        findings=finding_models,
        classification_summary=classification,
        name_conflicts=[ImportNameConflict(**nc) for nc in outcome.name_conflicts],
        requires_name_conflict_choice=bool(outcome.name_conflicts),
        dry_run=dry_run,
        preview_token=token,
    )


def _assert_apply_allowed(db: Session, body: ImportApplyRequest) -> ValidationOutcome:
    outcome = validate_import_bundle(db, body.bundle, mode=body.mode, clone_name_suffix=body.clone_name_suffix or " (copy)")
    if not outcome.ok:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "IMPORT_VALIDATION_FAILED", "conflicts": outcome.conflicts},
        )
    expected = preview_token_for(body.bundle, body.mode)
    if not body.preview_token or body.preview_token != expected:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error_code": "IMPORT_PREVIEW_TOKEN_MISMATCH", "message": "Call /import/preview first and pass preview_token."},
        )
    if not body.confirm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error_code": "IMPORT_CONFIRM_REQUIRED", "message": "Set confirm=true after reviewing preview."},
        )
    return outcome


def apply_import(db: Session, body: ImportApplyRequest, *, request: Any = None) -> ImportApplyResponse:
    mode = require_supported_import_mode(body.mode)
    body = body.model_copy(update={"mode": mode})

    idempotency_key = _normalize_idempotency_key(body.idempotency_key)
    if idempotency_key is not None:
        _acquire_import_apply_idempotency_lock(db, idempotency_key)
        prior = _find_completed_import_apply(db, idempotency_key)
        if prior is not None:
            return prior

    _assert_apply_allowed(db, body)
    bundle = deepcopy(body.bundle)
    suffix = (body.clone_name_suffix or " (copy)") if mode == "clone" else ""

    # E-124: never create a same-name duplicate silently. The gate runs under an advisory lock so two
    # concurrent applies of the same preview cannot both pass it.
    _acquire_import_name_gate_lock(db)
    name_conflicts = find_name_conflicts(db, bundle, mode=mode, suffix=suffix)
    choice = body.on_name_conflict
    if name_conflicts and choice is None:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "IMPORT_NAME_CONFLICT_UNRESOLVED",
                "message": (
                    "Some connectors, streams or destinations in this import already exist by name. Nothing was imported. "
                    "Choose skip (do not create them) or rename (create them under a new unique name) and apply again."
                ),
                "name_conflicts": name_conflicts,
                "choices": ["skip", "rename"],
            },
        )
    conflict_by_connector = {c["export_id"]: c for c in name_conflicts if c["entity_type"] == "connector"}
    conflict_by_destination = {c["export_id"]: c for c in name_conflicts if c["entity_type"] == "destination"}
    conflict_by_stream = {c["export_id"]: c for c in name_conflicts if c["entity_type"] == "stream"}
    taken_connector_names: set[str] = set()
    taken_stream_names: set[str] = set()
    taken_destination_names: set[str] = set()
    if name_conflicts and choice == "rename":
        taken_connector_names = set(existing_name_index(db, Connector)) | {
            normalize_name(import_connector_name(c, suffix)) for c in (bundle.get("connectors") or []) if isinstance(c, dict)
        }
        taken_stream_names = set(existing_name_index(db, Stream)) | {
            normalize_name(import_stream_name(s, suffix)) for s in (bundle.get("streams") or []) if isinstance(s, dict)
        }
        taken_destination_names = set(existing_name_index(db, Destination)) | {
            normalize_name(import_destination_name(d, int(d["id"])))
            for d in (bundle.get("destinations") or [])
            if isinstance(d, dict) and d.get("id") is not None
        }
    skipped: list[ImportSkippedEntity] = []
    renamed: list[ImportRenamedEntity] = []
    skipped_destination_ids: set[int] = set()

    connectors = bundle.get("connectors") or []
    sources = bundle.get("sources") or []
    streams = bundle.get("streams") or []
    mappings = bundle.get("mappings") or []
    enrichments = bundle.get("enrichments") or []
    destinations = bundle.get("destinations") or []
    routes = bundle.get("routes") or []
    checkpoints = bundle.get("checkpoints") or []

    dest_old_to_new: dict[int, int] = {}
    for d in destinations:
        if not isinstance(d, dict):
            continue
        old_id = int(d["id"])
        dest_name = import_destination_name(d, old_id)
        dest_conflict = conflict_by_destination.get(old_id)
        original_dest_name = dest_name
        if dest_conflict is not None:
            if choice == "skip":
                skipped.append(
                    ImportSkippedEntity(
                        entity_type="destination",
                        name=dest_name,
                        export_id=old_id,
                        reason="NAME_EXISTS",
                        existing_ids=list(dest_conflict["existing_ids"]),
                    )
                )
                skipped_destination_ids.add(old_id)
                continue
            dest_name = unique_name(dest_name, taken_destination_names)
            taken_destination_names.add(normalize_name(dest_name))
        row = Destination(
            name=dest_name,
            destination_type=str(d.get("destination_type") or "WEBHOOK_POST"),
            config_json=_strip_mask_placeholders(dict(d.get("config_json") or {})),
            rate_limit_json=dict(d.get("rate_limit_json") or {}),
            enabled=bool(d.get("enabled", True)),
        )
        db.add(row)
        db.flush()
        dest_old_to_new[old_id] = int(row.id)
        if dest_name != original_dest_name:
            renamed.append(
                ImportRenamedEntity(
                    entity_type="destination", name=original_dest_name, new_name=dest_name, entity_id=int(row.id)
                )
            )

    conn_old_to_new: dict[int, int] = {}
    created_connectors: list[int] = []
    for c in connectors:
        if not isinstance(c, dict):
            continue
        old_id = int(c["id"])
        name = import_connector_name(c, suffix)
        original_name = name
        conn_conflict = conflict_by_connector.get(old_id)
        if conn_conflict is not None:
            if choice == "skip":
                skipped.append(
                    ImportSkippedEntity(
                        entity_type="connector",
                        name=name,
                        export_id=old_id,
                        reason="NAME_EXISTS",
                        existing_ids=list(conn_conflict["existing_ids"]),
                    )
                )
                continue
            name = unique_name(name, taken_connector_names)
            taken_connector_names.add(normalize_name(name))
        row = Connector(
            name=name,
            product_group=c.get("product_group"),
            description=c.get("description"),
            status="STOPPED",
        )
        db.add(row)
        db.flush()
        conn_old_to_new[old_id] = int(row.id)
        created_connectors.append(int(row.id))
        if name != original_name:
            renamed.append(
                ImportRenamedEntity(entity_type="connector", name=original_name, new_name=name, entity_id=int(row.id))
            )

    src_old_to_new: dict[int, int] = {}
    source_rows: dict[int, Source] = {}
    created_sources: list[int] = []
    for s in sources:
        if not isinstance(s, dict):
            continue
        old_id = int(s["id"])
        new_cid = conn_old_to_new.get(int(s.get("connector_id", -1)))
        if new_cid is None:
            continue
        raw_auth = dict(s.get("auth_json") or {})
        auth_json = _strip_mask_placeholders(raw_auth)
        if not raw_auth:
            # Only a bundle that carried no auth at all gets the explicit default; an existing auth shape
            # (for example a webhook receiver's auth_mode) is restored as exported, never rewritten.
            auth_json = {"auth_type": "no_auth"}
        # Streams are always imported STOPPED/disabled, which is the safety gate. The Source flag is restored as
        # exported so push receivers do not answer 409 WEBHOOK_RECEIVER_DISABLED after a restore.
        source_type = str(s.get("source_type") or "HTTP_API_POLLING")
        config_json = _reset_imported_operational_state(_strip_mask_placeholders(dict(s.get("config_json") or {})))
        if source_type in WEBHOOK_SOURCE_TYPES:
            config_json["receiver_key"] = _unused_receiver_key(db, config_json.get("receiver_key"))
        row = Source(
            connector_id=new_cid,
            source_type=source_type,
            config_json=config_json,
            auth_json=auth_json,
            enabled=bool(s.get("enabled", True)),
        )
        db.add(row)
        db.flush()
        src_old_to_new[old_id] = int(row.id)
        created_sources.append(int(row.id))
        source_rows[int(row.id)] = row

    stream_old_to_new: dict[int, int] = {}
    stream_rows: dict[int, Stream] = {}
    created_streams: list[int] = []
    for st in streams:
        if not isinstance(st, dict):
            continue
        old_id = int(st["id"])
        new_cid = conn_old_to_new.get(int(st.get("connector_id", -1)))
        new_sid = src_old_to_new.get(int(st.get("source_id", -1)))
        if new_cid is None or new_sid is None:
            continue
        name = import_stream_name(st, suffix)
        original_name = name
        stream_conflict = conflict_by_stream.get(old_id)
        if stream_conflict is not None:
            if choice == "skip":
                skipped.append(
                    ImportSkippedEntity(
                        entity_type="stream",
                        name=name,
                        export_id=old_id,
                        reason="NAME_EXISTS",
                        existing_ids=list(stream_conflict["existing_ids"]),
                    )
                )
                continue
            name = unique_name(name, taken_stream_names)
            taken_stream_names.add(normalize_name(name))
        row = Stream(
            connector_id=new_cid,
            source_id=new_sid,
            name=name,
            stream_type=str(st.get("stream_type") or "HTTP_API_POLLING"),
            config_json=_strip_mask_placeholders(dict(st.get("config_json") or {})),
            polling_interval=int(st.get("polling_interval") or 60),
            enabled=False,
            status="STOPPED",
            rate_limit_json=dict(st.get("rate_limit_json") or {}),
        )
        db.add(row)
        db.flush()
        add_stream_rules(db, int(row.id), st)
        stream_old_to_new[old_id] = int(row.id)
        stream_rows[int(row.id)] = row
        created_streams.append(int(row.id))
        if name != original_name:
            renamed.append(
                ImportRenamedEntity(entity_type="stream", name=original_name, new_name=name, entity_id=int(row.id))
            )

    # A receiver source may pin its stream by id; remap it to the stream created above (or drop a dangling pin).
    for src_row in source_rows.values():
        cfg = dict(src_row.config_json or {})
        if cfg.get("stream_id") is not None:
            try:
                mapped = stream_old_to_new.get(int(cfg["stream_id"]))
            except (TypeError, ValueError):
                mapped = None
            if mapped is None:
                cfg.pop("stream_id", None)
            else:
                cfg["stream_id"] = mapped
            src_row.config_json = cfg

    for m in mappings:
        if not isinstance(m, dict):
            continue
        new_sid = stream_old_to_new.get(int(m.get("stream_id", -1)))
        if new_sid is None:
            continue
        row = Mapping(
            stream_id=new_sid,
            event_array_path=m.get("event_array_path"),
            event_root_path=m.get("event_root_path"),
            field_mappings_json=dict(m.get("field_mappings_json") or {}),
            raw_payload_mode=m.get("raw_payload_mode"),
        )
        db.add(row)

    for e in enrichments:
        if not isinstance(e, dict):
            continue
        new_sid = stream_old_to_new.get(int(e.get("stream_id", -1)))
        if new_sid is None:
            continue
        row = Enrichment(
            stream_id=new_sid,
            enrichment_json=dict(e.get("enrichment_json") or {}),
            override_policy=str(e.get("override_policy") or "KEEP_EXISTING"),
            enabled=bool(e.get("enabled", True)),
        )
        db.add(row)

    if mode != "clone":
        for c in checkpoints:
            if not isinstance(c, dict):
                continue
            new_sid = stream_old_to_new.get(int(c.get("stream_id", -1)))
            if new_sid is None:
                continue
            row = Checkpoint(
                stream_id=new_sid,
                checkpoint_type=str(c.get("checkpoint_type") or "CUSTOM_FIELD"),
                checkpoint_value_json=dict(c.get("checkpoint_value_json") or {}),
            )
            db.add(row)

    created_dest_ids = list(dest_old_to_new.values())
    unresolved_route_destinations: list[dict[str, Any]] = []
    route_id_maps: dict[int, dict[int, int]] = {new_sid: {} for new_sid in stream_rows}
    for r in routes:
        if not isinstance(r, dict):
            continue
        new_stream = stream_old_to_new.get(int(r.get("stream_id", -1)))
        if new_stream is None:
            continue
        old_dest = int(r.get("destination_id", -1))
        if old_dest in skipped_destination_ids:
            skipped.append(
                ImportSkippedEntity(
                    entity_type="route",
                    name=f"route {r.get('id')} -> destination {old_dest}",
                    export_id=int(r["id"]) if r.get("id") is not None else None,
                    reason="DESTINATION_SKIPPED",
                )
            )
            continue
        if old_dest in dest_old_to_new:
            new_dest = int(dest_old_to_new[old_dest])
        elif mode == "clone" and db.get(Destination, old_dest) is not None:
            # Same-environment clone reuses existing local destinations. Cross-env
            # additive import must never fall back to raw foreign numeric IDs.
            new_dest = old_dest
        else:
            unresolved_route_destinations.append(
                {
                    "route_export_id": r.get("id"),
                    "destination_export_id": old_dest,
                    "stream_id": new_stream,
                }
            )
            continue
        row = Route(
            stream_id=new_stream,
            destination_id=new_dest,
            name=(str(r.get("name") or "").strip()[:255] or None),
            description=(str(r.get("description") or "").strip()[:1024] or None),
            enabled=bool(r.get("enabled", True)),
            failure_policy=str(r.get("failure_policy") or "LOG_AND_CONTINUE"),
            formatter_config_json=dict(r.get("formatter_config_json") or {}),
            rate_limit_json=dict(r.get("rate_limit_json") or {}),
            status=str(r.get("status") or "ENABLED"),
            disable_reason=r.get("disable_reason"),
        )
        db.add(row)
        db.flush()
        _add_imported_route_children(db, r, int(row.id))
        try:
            route_id_maps[new_stream][int(r["id"])] = int(row.id)
        except (KeyError, TypeError, ValueError):
            pass

    if unresolved_route_destinations:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error_code": "IMPORT_ROUTE_DESTINATION_UNMAPPED",
                "message": (
                    "Import refused to bind routes to foreign destination IDs. "
                    "Every route destination_id must remap via destinations included in the bundle."
                ),
                "unresolved": unresolved_route_destinations[:20],
            },
        )

    # Governance route_overrides carry the exported Route ids; point them at the Routes created above
    # (overrides for Routes that were not imported with the same Stream are dropped).
    for new_sid, stream_row in stream_rows.items():
        _remap_governance_route_ids(stream_row, route_id_maps[new_sid])

    audit_details: dict[str, Any] = {
        "mode": mode,
        "streams_created": len(created_streams),
        "connectors_created": len(created_connectors),
        "destinations_created": len(dest_old_to_new),
        "name_conflict_choice": choice if name_conflicts else None,
        "skipped": len(skipped),
        "renamed": len(renamed),
    }
    if idempotency_key is not None:
        audit_details["idempotency_key"] = idempotency_key
    journal.record_audit_event(
        db,
        action="IMPORT_APPLIED",
        details=audit_details,
        request=request,
    )

    redirect_path = None
    if len(created_streams) == 1:
        redirect_path = f"/streams/{created_streams[0]}/runtime"
    elif len(created_connectors) == 1:
        redirect_path = f"/connectors/{created_connectors[0]}"

    secrets_to_reenter: list[ImportSecretReentry] = []
    for item in collect_secret_reentry(bundle):
        if item["entity_type"] == "connector":
            new_entity = conn_old_to_new.get(int(item["export_id"])) if item["export_id"] is not None else None
            edit_path = f"/connectors/{new_entity}" if new_entity is not None else ""
        else:
            new_entity = dest_old_to_new.get(int(item["export_id"])) if item["export_id"] is not None else None
            edit_path = f"/destinations/{new_entity}" if new_entity is not None else ""
        if new_entity is None:
            continue
        # The name it was created with: a renamed copy must not be confused with the original.
        entity_model = Connector if item["entity_type"] == "connector" else Destination
        display_name = str(db.query(entity_model.name).filter(entity_model.id == int(new_entity)).scalar() or item["name"])
        secrets_to_reenter.append(
            ImportSecretReentry(
                entity_type=item["entity_type"],
                entity_id=int(new_entity),
                name=display_name,
                source_type=item["source_type"],
                fields=list(item["fields"]),
                blocks_operation=bool(item["blocks_operation"]),
                message=str(item["message"]).replace(repr(item["name"]), repr(display_name), 1),
                edit_path=edit_path,
            )
        )

    response = ImportApplyResponse(
        ok=True,
        created=ImportApplyEntityIds(
            connector_ids=created_connectors,
            source_ids=created_sources,
            stream_ids=created_streams,
            destination_ids=created_dest_ids,
        ),
        skipped=skipped,
        renamed=renamed,
        secrets_to_reenter=secrets_to_reenter,
        redirect_path=redirect_path,
        idempotency_key=idempotency_key,
        idempotent_replay=False,
    )
    if idempotency_key is not None:
        _record_import_apply_operation(
            db,
            idempotency_key=idempotency_key,
            mode=mode,
            response=response.model_copy(update={"idempotent_replay": False}),
            request=request,
        )
    db.commit()
    return response


def clone_connector(db: Session, connector_id: int, name_suffix: str) -> tuple[int, list[int], str]:
    bundle = build_connector_export(
        db,
        connector_id,
        include_streams=True,
        include_routes=True,
        include_checkpoints=False,
        include_destinations=False,
        strict_masking=False,
        # A clone stays inside this installation and keeps the samples of its original.
        event_samples=True,
    )
    if not bundle.get("connectors"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"error_code": "CONNECTOR_NOT_FOUND", "message": str(connector_id)})
    body = ImportApplyRequest(
        bundle=bundle,
        mode="clone",
        confirm=True,
        preview_token=preview_token_for(bundle, "clone"),
        clone_name_suffix=name_suffix,
        # Repeated clones of the same connector are intended; give each copy a unique name (E-124).
        on_name_conflict="rename",
    )
    res = apply_import(db, body)
    # Same-environment clone: the original rows still hold the real secrets that the (masked) bundle could not
    # carry. Copy them server-side into the clone so it stays a faithful copy; nothing is returned to the client.
    originals = db.query(Source).filter(Source.connector_id == connector_id).order_by(Source.id.asc()).all()
    clones = (
        db.query(Source).filter(Source.id.in_(list(res.created.source_ids))).order_by(Source.id.asc()).all()
        if res.created.source_ids
        else []
    )
    for original, clone in zip(originals, clones):
        clone.config_json = restore_stripped_secrets(dict(clone.config_json or {}), dict(original.config_json or {}))
        clone.auth_json = restore_stripped_secrets(dict(clone.auth_json or {}), dict(original.auth_json or {}))
    # Streams carry masked request bodies / secret-named options the same way; restore them from the originals.
    original_streams = db.query(Stream).filter(Stream.connector_id == connector_id).order_by(Stream.id.asc()).all()
    cloned_streams = (
        db.query(Stream).filter(Stream.id.in_(list(res.created.stream_ids))).order_by(Stream.id.asc()).all()
        if res.created.stream_ids
        else []
    )
    for original_stream, cloned_stream in zip(original_streams, cloned_streams):
        cloned_stream.config_json = restore_stripped_secrets(
            dict(cloned_stream.config_json or {}), dict(original_stream.config_json or {})
        )
    if clones or cloned_streams:
        db.commit()
    cid = res.created.connector_ids[0]
    sids = list(res.created.stream_ids)
    path = res.redirect_path or f"/connectors/{cid}"
    return cid, sids, path


def clone_stream(db: Session, stream_id: int, name_suffix: str) -> int:
    st = db.get(Stream, stream_id)
    if st is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail={"error_code": "STREAM_NOT_FOUND", "message": str(stream_id)})

    name = str(st.name or "stream") + name_suffix
    new_stream = Stream(
        connector_id=st.connector_id,
        source_id=st.source_id,
        name=name,
        stream_type=st.stream_type,
        config_json=deepcopy(st.config_json or {}),
        polling_interval=int(st.polling_interval or 60),
        enabled=False,
        status="STOPPED",
        rate_limit_json=deepcopy(st.rate_limit_json or {}),
    )
    db.add(new_stream)
    db.flush()
    new_id = int(new_stream.id)
    add_stream_rules(db, new_id, stream_rule_rows(db, [stream_id], mask=False).get(stream_id, {}))

    m = db.query(Mapping).filter(Mapping.stream_id == stream_id).first()
    if m:
        db.add(
            Mapping(
                stream_id=new_id,
                event_array_path=m.event_array_path,
                event_root_path=m.event_root_path,
                field_mappings_json=deepcopy(m.field_mappings_json or {}),
                raw_payload_mode=m.raw_payload_mode,
            )
        )
    e = db.query(Enrichment).filter(Enrichment.stream_id == stream_id).first()
    if e:
        db.add(
            Enrichment(
                stream_id=new_id,
                enrichment_json=deepcopy(e.enrichment_json or {}),
                override_policy=e.override_policy,
                enabled=e.enabled,
            )
        )
    route_id_map: dict[int, int] = {}
    for r in db.query(Route).filter(Route.stream_id == stream_id).order_by(Route.id).all():
        new_route = Route(
            stream_id=new_id,
            destination_id=int(r.destination_id),
            name=r.name,
            description=r.description,
            enabled=r.enabled,
            failure_policy=r.failure_policy,
            formatter_config_json=deepcopy(r.formatter_config_json or {}),
            rate_limit_json=deepcopy(r.rate_limit_json or {}),
            status=r.status,
            disable_reason=r.disable_reason,
        )
        db.add(new_route)
        db.flush()
        route_id_map[int(r.id)] = int(new_route.id)
        _clone_route_children(db, int(r.id), int(new_route.id))
    _remap_governance_route_ids(new_stream, route_id_map)
    db.commit()
    return new_id


def _clone_route_children(db: Session, old_route_id: int, new_route_id: int) -> None:
    """Copy Route-level processing state (protection, classification, policy, transform) to a cloned Route.

    A cloned Stream keeps the same Destinations, so it must also keep the same per-Route data protection;
    otherwise starting the clone would deliver unprotected data to Destinations that the source Stream protects.
    """
    for rule in db.query(RouteProtectionRule).filter(RouteProtectionRule.route_id == old_route_id).order_by(RouteProtectionRule.id).all():
        db.add(
            RouteProtectionRule(
                route_id=new_route_id,
                field_path=rule.field_path,
                sensitivity_class=rule.sensitivity_class,
                protection_mode=rule.protection_mode,
                enabled=rule.enabled,
                # Findings belong to the source Stream; the clone must not reference them.
                source_finding_id=None,
                created_by=rule.created_by,
            )
        )
    for crule in db.query(RouteClassificationRule).filter(RouteClassificationRule.route_id == old_route_id).order_by(RouteClassificationRule.id).all():
        db.add(
            RouteClassificationRule(
                route_id=new_route_id,
                name=crule.name,
                enabled=crule.enabled,
                condition_json=deepcopy(crule.condition_json or {}),
                classification_level=crule.classification_level,
            )
        )
    for prule in db.query(RoutePolicyRule).filter(RoutePolicyRule.route_id == old_route_id).order_by(RoutePolicyRule.id).all():
        db.add(
            RoutePolicyRule(
                route_id=new_route_id,
                name=prule.name,
                enabled=prule.enabled,
                condition_json=deepcopy(prule.condition_json or {}),
                action_type=prule.action_type,
            )
        )
    rm = db.query(RouteMapping).filter(RouteMapping.route_id == old_route_id).first()
    if rm is not None:
        db.add(
            RouteMapping(
                route_id=new_route_id,
                field_mappings_json=deepcopy(rm.field_mappings_json or {}),
                raw_payload_mode=rm.raw_payload_mode,
            )
        )
    re_ = db.query(RouteEnrichment).filter(RouteEnrichment.route_id == old_route_id).first()
    if re_ is not None:
        db.add(
            RouteEnrichment(
                route_id=new_route_id,
                enrichment_json=deepcopy(re_.enrichment_json or {}),
                override_policy=re_.override_policy,
                enabled=re_.enabled,
            )
        )


def _add_imported_route_children(db: Session, route_row: dict[str, Any], new_route_id: int) -> None:
    """Create Route-level processing state embedded on an exported Route (see export_builder).

    Bundles exported before Route children were included simply lack these keys and import unchanged.
    """
    for p in route_row.get("protection_rules") or []:
        if not isinstance(p, dict):
            continue
        db.add(
            RouteProtectionRule(
                route_id=new_route_id,
                field_path=str(p["field_path"]),
                sensitivity_class=str(p["sensitivity_class"]),
                protection_mode=str(p["protection_mode"]),
                enabled=bool(p.get("enabled", True)),
                source_finding_id=None,
                created_by=str(p.get("created_by") or "import"),
            )
        )
    for c in route_row.get("classification_rules") or []:
        if not isinstance(c, dict):
            continue
        db.add(
            RouteClassificationRule(
                route_id=new_route_id,
                name=str(c["name"]),
                enabled=bool(c.get("enabled", True)),
                condition_json=dict(c.get("condition_json") or {}),
                classification_level=str(c["classification_level"]),
            )
        )
    for pr in route_row.get("policy_rules") or []:
        if not isinstance(pr, dict):
            continue
        db.add(
            RoutePolicyRule(
                route_id=new_route_id,
                name=str(pr["name"]),
                enabled=bool(pr.get("enabled", True)),
                condition_json=dict(pr.get("condition_json") or {}),
                action_type=str(pr["action_type"]),
            )
        )
    rm = route_row.get("route_mapping")
    if isinstance(rm, dict):
        db.add(
            RouteMapping(
                route_id=new_route_id,
                field_mappings_json=dict(rm.get("field_mappings_json") or {}),
                raw_payload_mode=rm.get("raw_payload_mode"),
            )
        )
    re_ = route_row.get("route_enrichment")
    if isinstance(re_, dict):
        db.add(
            RouteEnrichment(
                route_id=new_route_id,
                # Masked secret placeholders are dropped, never persisted as literal values.
                enrichment_json=_strip_mask_placeholders(dict(re_.get("enrichment_json") or {})),
                override_policy=str(re_.get("override_policy") or "KEEP_EXISTING"),
                enabled=bool(re_.get("enabled", True)),
            )
        )


def _remap_governance_route_ids(stream: Stream, route_id_map: dict[int, int]) -> None:
    """Remap both the flattened and per-rule override representations."""
    config = stream.config_json if isinstance(stream.config_json, dict) else None
    governance = config.get("governance") if config else None
    if not isinstance(governance, dict):
        return

    def remap(items: list[Any]) -> list[Any]:
        result: list[Any] = []
        for item in items:
            if isinstance(item, dict) and item.get("route_id") is not None:
                try:
                    old = int(item["route_id"])
                except (TypeError, ValueError):
                    continue
                if old not in route_id_map:
                    continue
                item = {**item, "route_id": route_id_map[old]}
            result.append(item)
        return result

    updated = dict(governance)
    if isinstance(governance.get("route_overrides"), list):
        updated["route_overrides"] = remap(governance["route_overrides"])
    if isinstance(governance.get("rules"), list):
        updated["rules"] = [
            {**rule, "route_overrides": remap(rule["route_overrides"])}
            if isinstance(rule, dict) and isinstance(rule.get("route_overrides"), list)
            else rule
            for rule in governance["rules"]
        ]
    stream.config_json = {**config, "governance": updated}


def _export_refused(exc: ExportNotMaskedError) -> HTTPException:
    """E-123: an export that still carries a secret after masking is never handed out."""

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "error_code": "EXPORT_SECRETS_NOT_MASKED",
            "message": (
                "Export refused: a stored secret could not be masked, so the file was not created. "
                "No secret value is included in this response."
            ),
            "issues": exc.issues[:20],
        },
    )


def export_workspace_bundle(
    db: Session,
    *,
    include_checkpoints: bool,
    include_destinations: bool,
) -> dict[str, Any]:
    try:
        return build_workspace_export(
            db, include_checkpoints=include_checkpoints, include_destinations=include_destinations
        )
    except ExportNotMaskedError as exc:
        raise _export_refused(exc) from exc


def export_connector_bundle(
    db: Session,
    connector_id: int,
    *,
    include_streams: bool,
    include_routes: bool,
    include_checkpoints: bool,
    include_destinations: bool,
) -> dict[str, Any]:
    try:
        return build_connector_export(
            db,
            connector_id,
            include_streams=include_streams,
            include_routes=include_routes,
            include_checkpoints=include_checkpoints,
            include_destinations=include_destinations,
        )
    except ExportNotMaskedError as exc:
        raise _export_refused(exc) from exc


def export_stream_bundle(
    db: Session,
    stream_id: int,
    *,
    include_routes: bool,
    include_checkpoints: bool,
    include_destinations: bool,
) -> dict[str, Any]:
    try:
        return build_stream_export(
            db,
            stream_id,
            include_routes=include_routes,
            include_checkpoints=include_checkpoints,
            include_destinations=include_destinations,
        )
    except ExportNotMaskedError as exc:
        raise _export_refused(exc) from exc
