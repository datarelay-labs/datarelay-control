"""Build portable JSON configuration bundles (secrets masked)."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.backup.event_content import checkpoint_without_event, without_event_samples
from app.backup.export_validation import (
    build_export_integrity_report,
    redact_known_secret_literals,
)
from app.backup.schemas import ExportKind
from app.backup.stream_rules import stream_rule_rows
from app.checkpoints.models import Checkpoint
from app.connectors.models import Connector
from app.destinations.models import Destination
from app.enrichments.models import Enrichment
from app.mappings.models import Mapping
from app.route_classification.models import RouteClassificationRule
from app.route_policy.models import RoutePolicyRule
from app.route_protection.models import RouteProtectionRule
from app.route_transform.models import RouteEnrichment, RouteMapping
from app.routes.models import Route
from app.security.secrets import (
    MASKED_SECRET_SENTINEL,
    collect_secret_literals,
    is_template_placeholder,
    mask_config_payload,
    mask_embedded_body_fields,
    mask_http_headers,
    mask_secrets_and_pem,
    mask_source_auth_json,
    mask_source_config_json,
    SOURCE_SECRET_FIELDS,
)
from app.sources.models import Source
from app.streams.models import Stream


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.isoformat()


_MEDIA_TYPE_RE = re.compile(r"[A-Za-z][A-Za-z0-9.+\-]*/[A-Za-z0-9.+\-*]+(?:\s*;.*)?")


class ExportNotMaskedError(RuntimeError):
    """An export still carried a secret after masking; the file must not be handed out."""

    def __init__(self, issues: list[str]) -> None:
        super().__init__(f"export refused: {len(issues)} secret-masking issue(s)")
        self.issues = list(issues)


def _connector_dict(c: Connector) -> dict[str, Any]:
    return {
        "id": c.id,
        "name": c.name,
        "product_group": c.product_group,
        "description": c.description,
        "status": c.status,
        "created_at": _iso(c.created_at),
        "updated_at": _iso(c.updated_at),
    }


def _mask_source_auth_json(auth: dict[str, Any], source_type: str | None = None) -> dict[str, Any]:
    base = mask_embedded_body_fields(mask_source_auth_json(source_type, dict(auth or {})))
    ph = base.get("preflight_headers")
    if isinstance(ph, dict):
        try:
            base["preflight_headers"] = mask_http_headers({str(k): str(v) for k, v in ph.items()})
        except Exception:
            base["preflight_headers"] = mask_source_auth_json(source_type, ph)
    return base


def _source_dict(s: Source) -> dict[str, Any]:
    auth = _mask_source_auth_json(dict(s.auth_json or {}), s.source_type)
    config = mask_embedded_body_fields(mask_source_config_json(s.source_type, dict(s.config_json or {})))
    if config.get("receiver_key"):
        # Part of the webhook URL, and its only protection in "No auth" mode (BFS F-1506).
        config["receiver_key"] = MASKED_SECRET_SENTINEL
    return {
        "id": s.id,
        "connector_id": s.connector_id,
        "source_type": s.source_type,
        "config_json": config,
        "auth_json": auth,
        "enabled": s.enabled,
        "created_at": _iso(s.created_at),
        "updated_at": _iso(s.updated_at),
    }


def _stream_dict(st: Stream) -> dict[str, Any]:
    return {
        "id": st.id,
        "connector_id": st.connector_id,
        "source_id": st.source_id,
        "name": st.name,
        "stream_type": st.stream_type,
        "config_json": mask_embedded_body_fields(mask_config_payload(dict(st.config_json or {}))),
        "polling_interval": st.polling_interval,
        "enabled": st.enabled,
        "status": st.status,
        "rate_limit_json": dict(st.rate_limit_json or {}),
        "created_at": _iso(st.created_at),
        "updated_at": _iso(st.updated_at),
    }


def _stream_rows(db: Session, streams: list[Stream], *, event_samples: bool = False) -> list[dict[str, Any]]:
    children = stream_rule_rows(db, [int(s.id) for s in streams], mask=True)
    rows = [{**_stream_dict(s), **children.get(int(s.id), {})} for s in streams]
    if not event_samples:
        for row in rows:
            row["config_json"] = without_event_samples(row["config_json"])
    return rows


def _mapping_dict(m: Mapping) -> dict[str, Any]:
    return {
        "id": m.id,
        "stream_id": m.stream_id,
        "event_array_path": m.event_array_path,
        "event_root_path": m.event_root_path,
        "field_mappings_json": dict(m.field_mappings_json or {}),
        "raw_payload_mode": m.raw_payload_mode,
        "created_at": _iso(m.created_at),
        "updated_at": _iso(m.updated_at),
    }


def _enrichment_dict(e: Enrichment) -> dict[str, Any]:
    return {
        "id": e.id,
        "stream_id": e.stream_id,
        "enrichment_json": mask_secrets_and_pem(dict(e.enrichment_json or {})),
        "override_policy": e.override_policy,
        "enabled": e.enabled,
        "created_at": _iso(e.created_at),
        "updated_at": _iso(e.updated_at),
    }


def _destination_dict(d: Destination) -> dict[str, Any]:
    return {
        "id": d.id,
        "name": d.name,
        "destination_type": d.destination_type,
        "config_json": mask_config_payload(dict(d.config_json or {}), mask_all_header_values=True),
        "rate_limit_json": dict(d.rate_limit_json or {}),
        "enabled": d.enabled,
        "created_at": _iso(d.created_at),
        "updated_at": _iso(d.updated_at),
    }


def _route_children_by_route(db: Session, route_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Route-level processing state keyed by Route id (protection, classification, policy, transform).

    Children are embedded on each exported Route under optional keys that are only present when the Route
    has such rows, so bundles for Routes without children are unchanged and older bundles still import.
    Protection findings belong to the source Stream and are never exported. Route enrichment values are
    masked like other exported config because they are operator-entered static values.
    """
    out: dict[int, dict[str, Any]] = {}
    if not route_ids:
        return out

    def _slot(route_id: int) -> dict[str, Any]:
        return out.setdefault(int(route_id), {})

    for p in (
        db.query(RouteProtectionRule)
        .filter(RouteProtectionRule.route_id.in_(route_ids))
        .order_by(RouteProtectionRule.id.asc())
        .all()
    ):
        _slot(p.route_id).setdefault("protection_rules", []).append(
            {
                "field_path": p.field_path,
                "sensitivity_class": p.sensitivity_class,
                "protection_mode": p.protection_mode,
                "enabled": p.enabled,
                "created_by": p.created_by,
            }
        )
    for c in (
        db.query(RouteClassificationRule)
        .filter(RouteClassificationRule.route_id.in_(route_ids))
        .order_by(RouteClassificationRule.id.asc())
        .all()
    ):
        _slot(c.route_id).setdefault("classification_rules", []).append(
            {
                "name": c.name,
                "enabled": c.enabled,
                "condition_json": dict(c.condition_json or {}),
                "classification_level": c.classification_level,
            }
        )
    for pr in (
        db.query(RoutePolicyRule)
        .filter(RoutePolicyRule.route_id.in_(route_ids))
        .order_by(RoutePolicyRule.id.asc())
        .all()
    ):
        _slot(pr.route_id).setdefault("policy_rules", []).append(
            {
                "name": pr.name,
                "enabled": pr.enabled,
                "condition_json": dict(pr.condition_json or {}),
                "action_type": pr.action_type,
            }
        )
    for rm in db.query(RouteMapping).filter(RouteMapping.route_id.in_(route_ids)).order_by(RouteMapping.id.asc()).all():
        _slot(rm.route_id)["route_mapping"] = {
            "field_mappings_json": dict(rm.field_mappings_json or {}),
            "raw_payload_mode": rm.raw_payload_mode,
        }
    for re_ in (
        db.query(RouteEnrichment).filter(RouteEnrichment.route_id.in_(route_ids)).order_by(RouteEnrichment.id.asc()).all()
    ):
        _slot(re_.route_id)["route_enrichment"] = {
            "enrichment_json": mask_secrets_and_pem(dict(re_.enrichment_json or {})),
            "override_policy": re_.override_policy,
            "enabled": re_.enabled,
        }
    return out


def _route_rows(db: Session, routes: list[Route]) -> list[dict[str, Any]]:
    dest_names = _destination_name_map(db, {int(r.destination_id) for r in routes})
    children = _route_children_by_route(db, [int(r.id) for r in routes])
    rows: list[dict[str, Any]] = []
    for r in routes:
        row = _route_dict(r, destination_name=dest_names.get(int(r.destination_id)))
        row.update(children.get(int(r.id), {}))
        rows.append(row)
    return rows


def _route_dict(r: Route, *, destination_name: str | None = None) -> dict[str, Any]:
    dest_id = int(r.destination_id)
    ref: dict[str, Any] = {"id": dest_id}
    if destination_name:
        ref["name"] = destination_name
    row: dict[str, Any] = {
        "id": r.id,
        "name": r.name,
        "description": r.description,
        "stream_id": r.stream_id,
        "destination_id": dest_id,
        "destination_ref": ref,
        "enabled": r.enabled,
        "failure_policy": r.failure_policy,
        "formatter_config_json": dict(r.formatter_config_json or {}),
        "rate_limit_json": dict(r.rate_limit_json or {}),
        "status": r.status,
        "disable_reason": r.disable_reason,
        "created_at": _iso(r.created_at),
        "updated_at": _iso(r.updated_at),
    }
    if destination_name:
        row["destination_name"] = destination_name
    return row


def _destination_name_map(db: Session, dest_ids: set[int]) -> dict[int, str]:
    if not dest_ids:
        return {}
    rows = db.query(Destination).filter(Destination.id.in_(dest_ids)).all()
    return {int(d.id): str(d.name) for d in rows}


def _checkpoint_rows(db: Session, checkpoints: list[Checkpoint]) -> list[dict[str, Any]]:
    stream_ids = {int(c.stream_id) for c in checkpoints}
    configs = (
        {int(sid): config for sid, config in db.query(Stream.id, Stream.config_json).filter(Stream.id.in_(stream_ids)).all()}
        if stream_ids
        else {}
    )
    return [_checkpoint_dict(c, configs.get(int(c.stream_id))) for c in checkpoints]


def _checkpoint_dict(c: Checkpoint, stream_config: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "id": c.id,
        "stream_id": c.stream_id,
        "checkpoint_type": c.checkpoint_type,
        "checkpoint_value_json": mask_secrets_and_pem(checkpoint_without_event(c.checkpoint_value_json, stream_config)),
        "updated_at": _iso(c.updated_at),
    }


def _stored_secret_literals(db: Session, payload: dict[str, Any]) -> list[str]:
    """Secret values the exporter read from storage for the entities in ``payload``.

    The integrity report scans the finished bundle for these values, so ``secrets_masked`` can only
    be claimed when no stored secret survived serialization (whatever key it was stored under).
    """

    literals: list[str] = []
    source_ids = [int(s["id"]) for s in payload.get("sources") or [] if isinstance(s, dict) and s.get("id") is not None]
    if source_ids:
        for src in db.query(Source).filter(Source.id.in_(source_ids)).all():
            scope = SOURCE_SECRET_FIELDS.get(str(src.source_type or "").strip().upper(), {})
            literals.extend(collect_secret_literals(dict(src.config_json or {}), declared=scope.get("config_json")))
            literals.extend(collect_secret_literals(dict(src.auth_json or {}), declared=scope.get("auth_json")))
    stream_ids = [int(s["id"]) for s in payload.get("streams") or [] if isinstance(s, dict) and s.get("id") is not None]
    if stream_ids:
        for st in db.query(Stream).filter(Stream.id.in_(stream_ids)).all():
            literals.extend(collect_secret_literals(dict(st.config_json or {})))
    for rules in stream_rule_rows(db, stream_ids, mask=False).values():
        for key in ("classification_rules", "policy_rules"):
            for rule in rules.get(key, []):
                literals.extend(collect_secret_literals(rule["condition_json"]))
    dest_ids = [int(d["id"]) for d in payload.get("destinations") or [] if isinstance(d, dict) and d.get("id") is not None]
    if dest_ids:
        for d in db.query(Destination).filter(Destination.id.in_(dest_ids)).all():
            cfg = dict(d.config_json or {})
            literals.extend(collect_secret_literals(cfg))
            headers = cfg.get("headers")
            if isinstance(headers, dict):
                literals.extend(
                    str(v)
                    for v in headers.values()
                    if isinstance(v, str) and v.strip() and not _is_benign_header_value(v)
                )
    return literals


def _is_benign_header_value(value: str) -> bool:
    """Media types / placeholders are not credentials (destination headers are all masked, but their values
    such as ``application/json`` must not be hunted by value across the rest of the bundle)."""

    text = value.strip()
    return bool(_MEDIA_TYPE_RE.fullmatch(text)) or is_template_placeholder(text)


def _finalize_integrity(db: Session, payload: dict[str, Any], *, strict_masking: bool) -> None:
    """Redact surviving stored secret values, attach ``export_integrity`` and refuse an unmasked export.

    ``secrets_masked`` is true only when key-name masking, the value scan and the final re-scan agree.
    ``masked_field_count`` / ``value_scan_redactions`` state what was masked (paths only, never values).
    """

    literals = _stored_secret_literals(db, payload)
    redactions = redact_known_secret_literals(payload, literals)
    report = build_export_integrity_report(payload, known_secret_literals=literals)
    report["value_scan_redactions"] = list(redactions)
    payload["export_integrity"] = report
    if strict_masking and not report["secrets_masked"]:
        raise ExportNotMaskedError([m for m in report["issues"] if "mask" in m])


def _base_bundle(*, export_kind: ExportKind, options: dict[str, Any]) -> dict[str, Any]:
    return {
        "version": 2,
        "export_kind": export_kind,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "export_options": options,
        "template_metadata": {},
        "connectors": [],
        "sources": [],
        "streams": [],
        "mappings": [],
        "enrichments": [],
        "destinations": [],
        "routes": [],
        "checkpoints": [],
    }


def build_workspace_export(
    db: Session,
    *,
    include_checkpoints: bool,
    include_destinations: bool,
    strict_masking: bool = True,
) -> dict[str, Any]:
    payload = _base_bundle(
        export_kind="workspace",
        options={"include_checkpoints": include_checkpoints, "include_destinations": include_destinations},
    )
    payload["connectors"] = [_connector_dict(r) for r in db.query(Connector).order_by(Connector.id.asc()).all()]
    payload["sources"] = [_source_dict(r) for r in db.query(Source).order_by(Source.id.asc()).all()]
    payload["streams"] = _stream_rows(db, db.query(Stream).order_by(Stream.id.asc()).all())
    payload["mappings"] = [_mapping_dict(r) for r in db.query(Mapping).order_by(Mapping.id.asc()).all()]
    payload["enrichments"] = [_enrichment_dict(r) for r in db.query(Enrichment).order_by(Enrichment.id.asc()).all()]
    if include_destinations:
        payload["destinations"] = [_destination_dict(r) for r in db.query(Destination).order_by(Destination.id.asc()).all()]
    routes = db.query(Route).order_by(Route.id.asc()).all()
    payload["routes"] = _route_rows(db, routes)
    if include_checkpoints:
        payload["checkpoints"] = _checkpoint_rows(db, db.query(Checkpoint).order_by(Checkpoint.id.asc()).all())
    _finalize_integrity(db, payload, strict_masking=strict_masking)
    return payload


def build_connector_export(
    db: Session,
    connector_id: int,
    *,
    include_streams: bool,
    include_routes: bool,
    include_checkpoints: bool,
    include_destinations: bool,
    strict_masking: bool = True,
    event_samples: bool = False,
) -> dict[str, Any]:
    c = db.get(Connector, connector_id)
    if c is None:
        return {}
    payload = _base_bundle(
        export_kind="connector",
        options={
            "connector_id": connector_id,
            "include_streams": include_streams,
            "include_routes": include_routes,
            "include_checkpoints": include_checkpoints,
            "include_destinations": include_destinations,
        },
    )
    payload["connectors"] = [_connector_dict(c)]
    sources = db.query(Source).filter(Source.connector_id == connector_id).order_by(Source.id.asc()).all()
    payload["sources"] = [_source_dict(s) for s in sources]
    if not include_streams:
        _finalize_integrity(db, payload, strict_masking=strict_masking)
        return payload
    streams = db.query(Stream).filter(Stream.connector_id == connector_id).order_by(Stream.id.asc()).all()
    stream_ids = [int(s.id) for s in streams]
    payload["streams"] = _stream_rows(db, streams, event_samples=event_samples)
    if stream_ids:
        payload["mappings"] = [
            _mapping_dict(m)
            for m in db.query(Mapping).filter(Mapping.stream_id.in_(stream_ids)).order_by(Mapping.id.asc()).all()
        ]
        payload["enrichments"] = [
            _enrichment_dict(e)
            for e in db.query(Enrichment).filter(Enrichment.stream_id.in_(stream_ids)).order_by(Enrichment.id.asc()).all()
        ]
        if include_checkpoints:
            payload["checkpoints"] = _checkpoint_rows(
                db, db.query(Checkpoint).filter(Checkpoint.stream_id.in_(stream_ids)).order_by(Checkpoint.id.asc()).all()
            )
        if include_routes:
            routes = db.query(Route).filter(Route.stream_id.in_(stream_ids)).order_by(Route.id.asc()).all()
            payload["routes"] = _route_rows(db, routes)
            if include_destinations:
                dest_ids = {int(r.destination_id) for r in routes}
                if dest_ids:
                    dest_rows = (
                        db.query(Destination).filter(Destination.id.in_(dest_ids)).order_by(Destination.id.asc()).all()
                    )
                    payload["destinations"] = [_destination_dict(d) for d in dest_rows]
    _finalize_integrity(db, payload, strict_masking=strict_masking)
    return payload


def build_stream_export(
    db: Session,
    stream_id: int,
    *,
    include_routes: bool,
    include_checkpoints: bool,
    include_destinations: bool,
    strict_masking: bool = True,
) -> dict[str, Any]:
    st = db.get(Stream, stream_id)
    if st is None:
        return {}
    conn = db.get(Connector, st.connector_id)
    src = db.get(Source, st.source_id)
    if conn is None or src is None:
        return {}
    payload = _base_bundle(
        export_kind="stream",
        options={
            "stream_id": stream_id,
            "include_routes": include_routes,
            "include_checkpoints": include_checkpoints,
            "include_destinations": include_destinations,
        },
    )
    payload["connectors"] = [_connector_dict(conn)]
    payload["sources"] = [_source_dict(src)]
    payload["streams"] = _stream_rows(db, [st])
    m = db.query(Mapping).filter(Mapping.stream_id == stream_id).first()
    if m:
        payload["mappings"] = [_mapping_dict(m)]
    e = db.query(Enrichment).filter(Enrichment.stream_id == stream_id).first()
    if e:
        payload["enrichments"] = [_enrichment_dict(e)]
    if include_checkpoints:
        cp = db.query(Checkpoint).filter(Checkpoint.stream_id == stream_id).first()
        if cp:
            payload["checkpoints"] = _checkpoint_rows(db, [cp])
    if include_routes:
        routes = db.query(Route).filter(Route.stream_id == stream_id).order_by(Route.id.asc()).all()
        payload["routes"] = _route_rows(db, routes)
        if include_destinations and routes:
            dest_ids = {int(r.destination_id) for r in routes}
            dest_rows = db.query(Destination).filter(Destination.id.in_(dest_ids)).order_by(Destination.id.asc()).all()
            payload["destinations"] = [_destination_dict(d) for d in dest_rows]
    _finalize_integrity(db, payload, strict_masking=strict_masking)
    return payload


def canonical_bundle_json(bundle: dict[str, Any]) -> str:
    """Deterministic JSON for hashing (sorted keys)."""

    return json.dumps(bundle, sort_keys=True, separators=(",", ":"), default=str)
