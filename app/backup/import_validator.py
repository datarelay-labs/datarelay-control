"""Validate import bundles before apply (schema, references, supported types)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from collections import defaultdict
from sqlalchemy.orm import Session

from app.backup.export_builder import canonical_bundle_json
from app.backup.export_validation import assert_bundle_json_roundtrip
from app.backup.name_conflicts import find_name_conflicts
from app.backup.secret_reentry import collect_secret_reentry
from app.backup.stream_rules import stream_rule_issues
from app.destinations.models import Destination
from app.destinations.adapters.registry import DestinationAdapterRegistry
from app.sources.adapters.registry import SourceAdapterRegistry
from app.runtime.state import StreamStatus
from app.streams.runtime_eligibility import PUSH_ONLY_SCHEDULER_STREAM_TYPES


def _bundle_identity_for_token(bundle: dict[str, Any]) -> dict[str, Any]:
    """Omit volatile export envelope fields so preview/apply tokens stay stable."""

    omit = frozenset({"export_integrity", "exported_at"})
    return {k: v for k, v in bundle.items() if k not in omit}


def preview_token_for(bundle: dict[str, Any], mode: str) -> str:
    raw = f"{canonical_bundle_json(_bundle_identity_for_token(bundle))}|{mode}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# Column limits of the tables the import writes to (String(255) names, String(64) type labels).
_NAME_MAX_LENGTH = 255
_TYPE_MAX_LENGTH = 64
_KNOWN_STREAM_STATUSES = frozenset(str(s.value) for s in StreamStatus)


def _content_issues(
    connectors: list[Any], streams: list[Any], destinations: list[Any], sources: list[Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate bundle content the normal UI/API forms would reject (lengths, required names, intervals).

    Returns ``(conflicts, warnings)``. Messages name the entity and the limit but never echo long values.
    """

    conflicts: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    def too_long(entity: str, ident: Any, field: str, value: Any, limit: int) -> None:
        if isinstance(value, str) and len(value) > limit:
            conflicts.append(
                {
                    "code": "FIELD_TOO_LONG",
                    "message": (
                        f"{entity} {ident}: {field} is {len(value)} characters; the maximum is {limit}. "
                        "Shorten it in the file and preview again."
                    ),
                    "details": {"entity": entity.lower(), "id": ident, "field": field, "length": len(value), "max": limit},
                }
            )

    for c in connectors:
        if not isinstance(c, dict):
            continue
        ident = c.get("id")
        if not str(c.get("name") or "").strip():
            conflicts.append(
                {
                    "code": "CONNECTOR_NAME_REQUIRED",
                    "message": f"Connector {ident}: name is empty. Every connector needs a name.",
                    "details": {"id": ident},
                }
            )
        too_long("Connector", ident, "name", c.get("name"), _NAME_MAX_LENGTH)
    for s in sources:
        if isinstance(s, dict):
            too_long("Source", s.get("id"), "source_type", s.get("source_type"), _TYPE_MAX_LENGTH)
    for st in streams:
        if not isinstance(st, dict):
            continue
        ident = st.get("id")
        label = f"Stream {ident}"
        if not str(st.get("name") or "").strip():
            conflicts.append(
                {
                    "code": "STREAM_NAME_REQUIRED",
                    "message": f"{label}: name is empty. Every stream needs a name.",
                    "details": {"id": ident},
                }
            )
        too_long("Stream", ident, "name", st.get("name"), _NAME_MAX_LENGTH)
        too_long("Stream", ident, "stream_type", st.get("stream_type"), _TYPE_MAX_LENGTH)
        interval = st.get("polling_interval")
        if interval is not None:
            valid = isinstance(interval, int) and not isinstance(interval, bool) and interval >= 1
            if not valid:
                conflicts.append(
                    {
                        "code": "INVALID_POLLING_INTERVAL",
                        "message": f"{label}: polling_interval must be a whole number of seconds, at least 1.",
                        "details": {"id": ident},
                    }
                )
        status_value = st.get("status")
        if status_value is not None and str(status_value) not in _KNOWN_STREAM_STATUSES:
            warnings.append(
                {
                    "code": "UNKNOWN_STREAM_STATUS",
                    "message": (
                        f"{label}: status is not a known stream status. Imported streams are always created "
                        "STOPPED and must be started after import."
                    ),
                }
            )
    for d in destinations:
        if not isinstance(d, dict):
            continue
        too_long("Destination", d.get("id"), "name", d.get("name"), _NAME_MAX_LENGTH)
        too_long("Destination", d.get("id"), "destination_type", d.get("destination_type"), _TYPE_MAX_LENGTH)
    return conflicts, warnings


def _supported_source_types() -> frozenset[str]:
    reg = SourceAdapterRegistry()
    return frozenset(str(k).upper() for k in reg._by_type.keys())  # noqa: SLF001


def _destination_supported(destination_type: str) -> bool:
    key = str(destination_type or "").strip().upper()
    if key == "WEBHOOK_POST":
        return True
    if key.startswith("SYSLOG"):
        return True
    return False


def _try_dest_adapter(destination_type: str) -> bool:
    try:
        DestinationAdapterRegistry().get(destination_type)
        return True
    except Exception:
        return _destination_supported(destination_type)


_ROUTE_FAILURE_POLICIES = frozenset(
    {"LOG_AND_CONTINUE", "PAUSE_STREAM_ON_FAILURE", "DISABLE_ROUTE_ON_FAILURE", "RETRY_AND_BACKOFF"}
)


# Optional Route child keys (absent in bundles exported before Route children were included).
_ROUTE_CHILD_LIST_REQUIRED_KEYS: dict[str, tuple[str, ...]] = {
    "protection_rules": ("field_path", "sensitivity_class", "protection_mode"),
    "classification_rules": ("name", "classification_level"),
    "policy_rules": ("name", "action_type"),
}
_ROUTE_CHILD_OBJECT_KEYS = ("route_mapping", "route_enrichment")


def _route_children_issues(route: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    for key, required in _ROUTE_CHILD_LIST_REQUIRED_KEYS.items():
        rows = route.get(key)
        if rows is None:
            continue
        if not isinstance(rows, list):
            issues.append(f"{key} must be an array")
            continue
        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                issues.append(f"{key}[{idx}] must be an object")
                continue
            missing = [f for f in required if not str(row.get(f) or "").strip()]
            if missing:
                issues.append(f"{key}[{idx}] is missing {', '.join(missing)}")
    protection_paths = [
        str(p.get("field_path"))
        for p in (route.get("protection_rules") if isinstance(route.get("protection_rules"), list) else [])
        if isinstance(p, dict) and p.get("field_path")
    ]
    if len(protection_paths) != len(set(protection_paths)):
        issues.append("protection_rules contains duplicate field_path entries")
    for key in _ROUTE_CHILD_OBJECT_KEYS:
        value = route.get(key)
        if value is not None and not isinstance(value, dict):
            issues.append(f"{key} must be an object")
    return issues


@dataclass
class ValidationOutcome:
    ok: bool
    export_kind: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)
    findings: list[dict[str, Any]] = field(default_factory=list)
    classification_summary: dict[str, int] = field(default_factory=dict)
    name_conflicts: list[dict[str, Any]] = field(default_factory=list)


def validate_import_bundle(
    db: Session, bundle: dict[str, Any], *, mode: str, clone_name_suffix: str = " (copy)"
) -> ValidationOutcome:
    conflicts: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    unsupported: list[str] = []
    findings: list[dict[str, Any]] = []

    if mode == "full_restore":
        return ValidationOutcome(
            ok=False,
            conflicts=[
                {
                    "code": "FULL_RESTORE_RETIRED",
                    "message": (
                        "mode=full_restore is retired. JSON import supports additive and clone only; "
                        "use PostgreSQL backup/restore for disaster recovery."
                    ),
                }
            ],
        )
    if mode not in ("additive", "clone"):
        return ValidationOutcome(
            ok=False,
            conflicts=[
                {
                    "code": "IMPORT_MODE_UNSUPPORTED",
                    "message": f"Unsupported import mode {mode!r}. Allowed: additive, clone.",
                }
            ],
        )

    if not isinstance(bundle, dict):
        return ValidationOutcome(ok=False, conflicts=[{"code": "INVALID_BUNDLE", "message": "Bundle must be a JSON object."}])

    version = bundle.get("version")
    if version not in (1, 2):
        conflicts.append(
            {
                "code": "UNSUPPORTED_VERSION",
                "message": f"Unsupported export version: {version!r}. Expected 1 or 2.",
            }
        )
        return ValidationOutcome(ok=False, conflicts=conflicts)

    export_kind = bundle.get("export_kind")
    if export_kind is not None and export_kind not in ("workspace", "connector", "stream"):
        warnings.append({"code": "UNKNOWN_EXPORT_KIND", "message": f"Unknown export_kind {export_kind!r}; proceeding as workspace-style import."})

    connectors = bundle.get("connectors") or []
    sources = bundle.get("sources") or []
    streams = bundle.get("streams") or []
    mappings = bundle.get("mappings") or []
    enrichments = bundle.get("enrichments") or []
    destinations = bundle.get("destinations") or []
    routes = bundle.get("routes") or []
    checkpoints = bundle.get("checkpoints") or []

    if not isinstance(connectors, list) or not connectors:
        conflicts.append({"code": "MISSING_CONNECTORS", "message": "Import bundle must include a non-empty connectors array."})
    if conflicts:
        return ValidationOutcome(ok=False, conflicts=conflicts)

    for issue in assert_bundle_json_roundtrip(bundle):
        conflicts.append({"code": "BUNDLE_JSON_INVALID", "message": issue})

    for c in connectors:
        if not isinstance(c, dict):
            conflicts.append({"code": "INVALID_CONNECTOR_ROW", "message": "Invalid connector entry (expected object)."})
            continue
        if c.get("id") is None:
            conflicts.append(
                {
                    "code": "CONNECTOR_MISSING_EXPORT_ID",
                    "message": f"Connector {c.get('name')!r} is missing export id; cannot remap graph.",
                    "details": {"name": c.get("name")},
                }
            )

    conn_name_to_ids: dict[str, list[int]] = defaultdict(list)
    for c in connectors:
        if isinstance(c, dict) and c.get("id") is not None:
            n = str(c.get("name") or "").strip()
            if n:
                conn_name_to_ids[n].append(int(c["id"]))
    for name, cids in conn_name_to_ids.items():
        if len(cids) > 1:
            msg = f"Bundle contains {len(cids)} connectors named {name!r}; resolve duplicates before import."
            conflicts.append(
                {
                    "code": "DUPLICATE_CONNECTOR_NAME_IN_BUNDLE",
                    "message": msg,
                    "details": {"name": name, "export_connector_ids": cids},
                }
            )
            findings.append(
                {
                    "classification": "blocked",
                    "entity_type": "connector",
                    "code": "DUPLICATE_CONNECTOR_NAME_IN_BUNDLE",
                    "message": msg,
                    "details": {"name": name, "export_connector_ids": cids},
                }
            )

    conn_ids_export = {int(c["id"]) for c in connectors if isinstance(c, dict) and c.get("id") is not None}
    for s in sources:
        if not isinstance(s, dict):
            conflicts.append({"code": "INVALID_SOURCE_ROW", "message": "Invalid source entry (expected object)."})
            continue
        cid = s.get("connector_id")
        if cid is None or int(cid) not in conn_ids_export:
            conflicts.append(
                {
                    "code": "SOURCE_CONNECTOR_MISMATCH",
                    "message": f"Source {s.get('id')} references connector_id {cid} not present in bundle.",
                }
            )

    stream_ids_export: set[int] = set()
    for st in streams:
        if not isinstance(st, dict):
            conflicts.append({"code": "INVALID_STREAM_ROW", "message": "Invalid stream entry (expected object)."})
            continue
        if st.get("id") is None:
            conflicts.append(
                {
                    "code": "STREAM_MISSING_EXPORT_ID",
                    "message": f"Stream {st.get('name')!r} is missing export id; cannot remap graph.",
                    "details": {"name": st.get("name")},
                }
            )
            continue
        sid = int(st["id"])
        stream_ids_export.add(sid)
        for issue in stream_rule_issues(st):
            conflicts.append({
                "code": "INVALID_STREAM_CHILD_ROW",
                "message": f"Stream {sid}: {issue}",
                "details": {"stream_export_id": sid},
            })
        if int(st.get("connector_id", -1)) not in conn_ids_export:
            conflicts.append(
                {
                    "code": "STREAM_CONNECTOR_MISMATCH",
                    "message": f"Stream {st.get('id')} references missing connector_id {st.get('connector_id')}.",
                }
            )
        if int(st.get("source_id", -1)) not in {int(x["id"]) for x in sources if isinstance(x, dict) and x.get("id") is not None}:
            conflicts.append(
                {
                    "code": "STREAM_SOURCE_MISMATCH",
                    "message": f"Stream {st.get('id')} references missing source_id {st.get('source_id')}.",
                }
            )

    stream_sig: dict[tuple[int, str], list[int]] = defaultdict(list)
    for st in streams:
        if not isinstance(st, dict) or st.get("id") is None:
            continue
        cid_e = int(st.get("connector_id", -1))
        nm = str(st.get("name") or "").strip()
        if nm:
            stream_sig[(cid_e, nm)].append(int(st["id"]))
    for (cid_e, nm), sids in stream_sig.items():
        if len(sids) > 1:
            msg = (
                f"Bundle contains duplicate stream names {nm!r} under export connector_id {cid_e} "
                f"(stream ids {sids})."
            )
            conflicts.append(
                {
                    "code": "DUPLICATE_STREAM_NAME_IN_BUNDLE",
                    "message": msg,
                    "details": {"export_connector_id": cid_e, "name": nm, "export_stream_ids": sids},
                }
            )
            findings.append(
                {
                    "classification": "blocked",
                    "entity_type": "stream",
                    "code": "DUPLICATE_STREAM_NAME_IN_BUNDLE",
                    "message": msg,
                    "details": {"export_connector_id": cid_e, "name": nm, "export_stream_ids": sids},
                }
            )

    content_conflicts, content_warnings = _content_issues(connectors, streams, destinations, sources)
    conflicts.extend(content_conflicts)
    warnings.extend(content_warnings)

    src_types = _supported_source_types()
    for s in sources:
        if not isinstance(s, dict):
            continue
        stype = str(s.get("source_type") or "").strip().upper()
        if stype not in src_types:
            unsupported.append(f"Unsupported source_type {stype!r} on source id={s.get('id')}")
            conflicts.append({"code": "UNSUPPORTED_SOURCE_TYPE", "message": f"Unsupported source_type {stype!r}."})

    for d in destinations:
        if not isinstance(d, dict):
            conflicts.append({"code": "INVALID_DESTINATION_ROW", "message": "Invalid destination entry."})
            continue
        if d.get("id") is None:
            conflicts.append(
                {
                    "code": "DESTINATION_MISSING_EXPORT_ID",
                    "message": f"Destination {d.get('name')!r} is missing export id; cannot remap routes.",
                    "details": {"name": d.get("name")},
                }
            )
            continue
        dtype = str(d.get("destination_type") or "")
        if not _try_dest_adapter(dtype):
            unsupported.append(f"Unsupported destination_type {dtype!r} on destination id={d.get('id')}")
            conflicts.append({"code": "UNSUPPORTED_DESTINATION_TYPE", "message": f"Unsupported destination_type {dtype!r}."})

    bundle_dest_ids = {int(d["id"]) for d in destinations if isinstance(d, dict) and d.get("id") is not None}

    for r in routes:
        if not isinstance(r, dict):
            conflicts.append({"code": "INVALID_ROUTE_ROW", "message": "Invalid route entry."})
            continue
        fp = str(r.get("failure_policy") or "LOG_AND_CONTINUE").strip()
        if fp not in _ROUTE_FAILURE_POLICIES:
            conflicts.append(
                {
                    "code": "INVALID_ROUTE_FAILURE_POLICY",
                    "message": f"Route {r.get('id')} has unsupported failure_policy {fp!r}.",
                    "details": {"route_export_id": r.get("id"), "failure_policy": fp},
                }
            )
        for issue in _route_children_issues(r):
            conflicts.append(
                {
                    "code": "INVALID_ROUTE_CHILD_ROW",
                    "message": f"Route {r.get('id')}: {issue}",
                    "details": {"route_export_id": r.get("id")},
                }
            )
        if int(r.get("stream_id", -1)) not in stream_ids_export:
            conflicts.append(
                {
                    "code": "ROUTE_STREAM_MISMATCH",
                    "message": f"Route {r.get('id')} references stream_id {r.get('stream_id')} missing from bundle.",
                }
            )
        did = int(r.get("destination_id", -1))
        if did in bundle_dest_ids:
            continue
        if db.get(Destination, did) is None:
            conflicts.append(
                {
                    "code": "MISSING_DESTINATION",
                    "message": (
                        f"Route {r.get('id')} references destination_id={did} which is not in the bundle "
                        "and does not exist in this database. Include destinations in the export or create the destination first."
                    ),
                    "details": {"destination_id": did, "route_export_id": r.get("id")},
                }
            )

    for m in mappings:
        if not isinstance(m, dict):
            conflicts.append({"code": "INVALID_MAPPING_ROW", "message": "Invalid mapping entry."})
            continue
        if int(m.get("stream_id", -1)) not in stream_ids_export:
            conflicts.append(
                {
                    "code": "MAPPING_STREAM_MISMATCH",
                    "message": f"Mapping {m.get('id')} references stream_id {m.get('stream_id')} missing from bundle.",
                }
            )

    for e in enrichments:
        if not isinstance(e, dict):
            conflicts.append({"code": "INVALID_ENRICHMENT_ROW", "message": "Invalid enrichment entry."})
            continue
        if int(e.get("stream_id", -1)) not in stream_ids_export:
            conflicts.append(
                {
                    "code": "ENRICHMENT_STREAM_MISMATCH",
                    "message": f"Enrichment {e.get('id')} references stream_id {e.get('stream_id')} missing from bundle.",
                }
            )

    for c in checkpoints:
        if not isinstance(c, dict):
            conflicts.append({"code": "INVALID_CHECKPOINT_ROW", "message": "Invalid checkpoint entry."})
            continue
        if int(c.get("stream_id", -1)) not in stream_ids_export:
            conflicts.append(
                {
                    "code": "CHECKPOINT_STREAM_MISMATCH",
                    "message": f"Checkpoint {c.get('id')} references stream_id {c.get('stream_id')} missing from bundle.",
                }
            )

    # Route linkage: routes require mapping rows for the same stream when the bundle includes streams.
    streams_with_mapping = {int(m.get("stream_id")) for m in mappings if isinstance(m, dict) and m.get("stream_id") is not None}
    streams_with_routes = {int(r.get("stream_id")) for r in routes if isinstance(r, dict) and r.get("stream_id") is not None}
    # Push (webhook receiver) streams are created without a stream-level mapping row, and routes that carry
    # their own route_mapping are processed from it (Route Processing). Neither shape needs a stream mapping.
    source_type_by_id = {
        int(x["id"]): str(x.get("source_type") or "").strip().upper()
        for x in sources
        if isinstance(x, dict) and x.get("id") is not None
    }
    push_stream_ids = {
        int(st["id"])
        for st in streams
        if isinstance(st, dict)
        and st.get("id") is not None
        and (
            str(st.get("stream_type") or "").strip().upper() in PUSH_ONLY_SCHEDULER_STREAM_TYPES
            or source_type_by_id.get(int(st.get("source_id", -1)), "") in PUSH_ONLY_SCHEDULER_STREAM_TYPES
        )
    }
    routes_by_stream: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in routes:
        if isinstance(r, dict) and r.get("stream_id") is not None:
            routes_by_stream[int(r["stream_id"])].append(r)
    route_mapped_stream_ids = {
        sid for sid, rs in routes_by_stream.items() if rs and all(isinstance(r.get("route_mapping"), dict) for r in rs)
    }
    # A Stream that passes the whole event through maps no field and has no mapping row (F-2815). What
    # the wizard saves in the Stream itself tells it from a bundle that lost its mappings.
    pass_through_stream_ids = {
        int(st["id"])
        for st in streams
        if isinstance(st, dict)
        and st.get("id") is not None
        and isinstance(st.get("config_json"), dict)
        and {"event_array_path", "event_root_path", "governance"} & set(st["config_json"])
    }
    mapping_exempt = push_stream_ids | route_mapped_stream_ids | pass_through_stream_ids
    streams_needing_mapping = {sid for sid in streams_with_routes if sid not in mapping_exempt}
    if routes and streams and streams_needing_mapping and not mappings:
        conflicts.append(
            {
                "code": "ROUTES_WITHOUT_MAPPINGS",
                "message": "Bundle includes routes but no mapping rows; streams with routes require mapping configuration.",
            }
        )
    elif routes and streams and streams_needing_mapping:
        for sid in sorted(streams_needing_mapping):
            if sid in stream_ids_export and sid not in streams_with_mapping:
                conflicts.append(
                    {
                        "code": "ROUTE_WITHOUT_MAPPING",
                        "message": (
                            f"Route references stream_id {sid} but no mapping row exists for that stream in the bundle. "
                            "Streams with routes require mapping configuration."
                        ),
                        "details": {"stream_id": sid},
                    }
                )

    # Connector / stream / destination name collisions with existing DB rows (E-124). Apply never creates a same-name
    # duplicate silently: it requires an explicit skip / rename choice for every collision listed here.
    name_conflicts = find_name_conflicts(db, bundle, mode=mode, suffix=clone_name_suffix)
    for nc in name_conflicts:
        kind = str(nc["entity_type"])
        findings.append(
            {
                "classification": "overwrite_candidate",
                "entity_type": nc["entity_type"],
                "code": f"{kind.upper()}_NAME_EXISTS",
                "message": nc["message"],
                "details": {
                    "name": nc["name"],
                    "existing_ids": nc["existing_ids"],
                    f"export_{kind}_id": nc["export_id"],
                },
            }
        )

    for item in collect_secret_reentry(bundle):
        if item["entity_type"] == "connector":
            warnings.append({"code": "MASKED_AUTH_IN_BUNDLE", "message": item["message"]})
        else:
            warnings.append({"code": "MASKED_DESTINATION_CONFIG", "message": item["message"]})

    tmpl = bundle.get("template_metadata") or {}
    if isinstance(tmpl, dict) and tmpl.get("template_id"):
        warnings.append(
            {
                "code": "TEMPLATE_METADATA_PRESENT",
                "message": "Bundle carries template metadata; verify template compatibility in the target environment.",
            }
        )

    counts = {
        "connectors": len(connectors),
        "sources": len(sources),
        "streams": len(streams),
        "mappings": len(mappings),
        "enrichments": len(enrichments),
        "destinations": len(destinations),
        "routes": len(routes),
        # A clone starts without a checkpoint, so none is announced.
        "checkpoints": 0 if mode == "clone" else len(checkpoints),
    }
    if mode == "clone" and checkpoints:
        warnings.append(
            {
                "code": "CLONE_WITHOUT_CHECKPOINTS",
                "message": (
                    "Checkpoints are not taken over in Clone mode: the copies start without a saved position. "
                    "Use Additive mode to continue where the exported Streams stopped."
                ),
            }
        )

    ok = not conflicts
    overwrite_n = len([f for f in findings if f.get("classification") == "overwrite_candidate"])
    classification_summary = {
        "safe_create": 1 if (ok and not findings) else 0,
        "overwrite_candidate": overwrite_n,
        "blocked": 0 if ok else len(conflicts),
    }
    return ValidationOutcome(
        ok=ok,
        export_kind=str(export_kind) if export_kind else None,
        counts=counts,
        conflicts=conflicts,
        warnings=warnings,
        unsupported=unsupported,
        findings=findings,
        classification_summary=classification_summary,
        name_conflicts=name_conflicts,
    )
