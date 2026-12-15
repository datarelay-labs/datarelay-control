"""Post-build checks for portable export bundles (masking, ordering, reference fields)."""

from __future__ import annotations

import json
from typing import Any

from app.security.secrets import is_sensitive_field_name, is_template_placeholder

_MASK = "********"

# Non-secret auth/config reference keys that must survive masking (operators re-bind secrets only).
_PRESERVED_AUTH_REFERENCE_KEYS = frozenset(
    {
        "auth_type",
        "oauth2_client_id",
        "oauth2_token_url",
        "oauth2_scope",
        "token_url",
        "token_path",
        "login_url",
        "login_path",
        "vendor",
        "jwt_issuer",
        "jwt_audience",
        "jwt_subject",
        "refresh_token_header_name",
        "refresh_token_header_prefix",
        "access_token_header_prefix",
        "access_token_json_path",
        "username_field",
        "password_field",
        "iam_role_arn",
        "external_id",
        "region",
        "bucket",
        "base_url",
        "path",
        "preflight_method",
        "preflight_path",
        "preflight_url",
        "preflight_enabled",
        "preflight_follow_redirects",
    }
)


def _is_marker(val: Any) -> bool:
    """True for values that carry no secret: empty, boolean flags, or the masked sentinel."""

    return (
        val is None
        or isinstance(val, bool)
        or val == ""
        or str(val).strip() == _MASK
        or is_template_placeholder(val)
    )


def _sensitive_leaf_values(obj: Any, path: str = "") -> list[tuple[str, Any]]:
    """Collect values for dict keys that match sensitive token names (case-insensitive)."""

    out: list[tuple[str, Any]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}" if path else str(k)
            if is_sensitive_field_name(str(k)):
                out.append((p, v))
            else:
                out.extend(_sensitive_leaf_values(v, p))
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            out.extend(_sensitive_leaf_values(item, f"{path}[{i}]"))
    return out


def _webhook_headers_leak(cfg: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    headers = cfg.get("headers")
    if not isinstance(headers, dict):
        return issues
    for hk, hv in headers.items():
        if hv in (None, "", _MASK):
            continue
        s = str(hv).strip()
        if s and s != _MASK:
            issues.append(f"destination config_json.headers[{hk!r}] is not masked")
    return issues


def _preflight_headers_leak(auth: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    ph = auth.get("preflight_headers")
    if not isinstance(ph, dict):
        return issues
    for hk, hv in ph.items():
        if hv in (None, "", _MASK):
            continue
        lk = str(hk).lower().replace("_", "-")
        sensitive_name = lk in ("authorization", "cookie", "x-api-key") or "secret" in lk or "token" in lk or "password" in lk
        if sensitive_name and str(hv).strip() and str(hv).strip() != _MASK:
            issues.append(f"source auth_json.preflight_headers[{hk!r}] is not masked")
    return issues


def verify_export_masking(bundle: dict[str, Any]) -> list[str]:
    """Return human-readable issues if any secret-shaped value appears unmasked."""

    issues: list[str] = []
    for i, s in enumerate(bundle.get("sources") or []):
        if not isinstance(s, dict):
            continue
        auth = s.get("auth_json") or {}
        if isinstance(auth, dict):
            for path, val in _sensitive_leaf_values(auth):
                if not _is_marker(val):
                    issues.append(f"sources[{i}] {path} must be masked or empty, got non-mask value")
            issues.extend(f"sources[{i}] {m}" for m in _preflight_headers_leak(auth))
        cfg = s.get("config_json") or {}
        if isinstance(cfg, dict):
            for path, val in _sensitive_leaf_values(cfg):
                if not _is_marker(val):
                    issues.append(f"sources[{i}] config_json {path} must be masked or empty")

    for i, st in enumerate(bundle.get("streams") or []):
        if not isinstance(st, dict):
            continue
        cfg = st.get("config_json") or {}
        if isinstance(cfg, dict):
            for path, val in _sensitive_leaf_values(cfg):
                if not _is_marker(val):
                    issues.append(f"streams[{i}] config_json {path} must be masked or empty")

        for key in ("classification_rules", "policy_rules"):
            for j, rule in enumerate(st.get(key) or []):
                if not isinstance(rule, dict):
                    continue
                for path, val in _sensitive_leaf_values(rule.get("condition_json", {})):
                    if not _is_marker(val):
                        issues.append(f"streams[{i}] {key}[{j}].condition_json {path} must be masked or empty")

    for i, d in enumerate(bundle.get("destinations") or []):
        if not isinstance(d, dict):
            continue
        cfg = d.get("config_json") or {}
        if isinstance(cfg, dict):
            issues.extend(f"destinations[{i}] {m}" for m in _webhook_headers_leak(cfg))
            for path, val in _sensitive_leaf_values(cfg):
                if not _is_marker(val):
                    issues.append(f"destinations[{i}] config_json {path} must be masked or empty")

    for i, r in enumerate(bundle.get("routes") or []):
        if not isinstance(r, dict):
            continue
        enrichment = r.get("route_enrichment")
        cfg = enrichment.get("enrichment_json") if isinstance(enrichment, dict) else None
        if isinstance(cfg, dict):
            for path, val in _sensitive_leaf_values(cfg):
                if not _is_marker(val):
                    issues.append(f"routes[{i}] route_enrichment.enrichment_json {path} must be masked or empty")

    for i, c in enumerate(bundle.get("checkpoints") or []):
        if not isinstance(c, dict):
            continue
        cp = c.get("checkpoint_value_json") or {}
        if isinstance(cp, dict):
            for path, val in _sensitive_leaf_values(cp):
                if not _is_marker(val):
                    issues.append(f"checkpoints[{i}] checkpoint_value_json {path} must be masked or empty")

    return issues


def _walk_leaf_strings(obj: Any, path: str = ""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk_leaf_strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk_leaf_strings(v, f"{path}[{i}]")
    elif isinstance(obj, str):
        yield path, obj


_MIN_SUBSTRING_SECRET_LEN = 8


def verify_no_secret_literals(bundle: dict[str, Any], known_secret_literals: list[str] | None) -> list[str]:
    """Value-based check: no stored secret value may appear anywhere in the exported bundle.

    Key-name checks cannot see a secret stored under an unexpected key; this scan compares every
    string leaf with the secret values the exporter itself read from the database. Values are never
    echoed in the returned messages.
    """

    literals = [lit for lit in dict.fromkeys(known_secret_literals or []) if lit and lit != _MASK]
    if not literals:
        return []
    issues: list[str] = []
    for path, leaf in _walk_leaf_strings(bundle):
        if path.startswith("export_integrity"):
            continue
        for lit in literals:
            if leaf == lit or (len(lit) >= _MIN_SUBSTRING_SECRET_LEN and lit in leaf):
                issues.append(f"{path} contains a stored secret value that must be masked")
                break
    return issues


def _redact_leaf(leaf: str, literals: list[str]) -> str:
    out = leaf
    for lit in literals:
        if out == lit:
            out = _MASK
        elif len(lit) >= _MIN_SUBSTRING_SECRET_LEN and lit in out:
            out = out.replace(lit, _MASK)
    return out


def redact_known_secret_literals(bundle: dict[str, Any], known_secret_literals: list[str] | None) -> list[str]:
    """Replace every stored secret value found anywhere in ``bundle`` by the mask sentinel (in place).

    This is the value-based backstop behind key-name masking: a secret copied into an innocent key, a
    free-text template or a note must not survive in the file. Returns the dotted paths that were
    redacted (never the values) so ``export_integrity`` can state what the exporter had to mask.
    """

    literals = sorted(
        {lit for lit in (known_secret_literals or []) if lit and lit != _MASK},
        key=len,
        reverse=True,
    )
    redacted: list[str] = []
    if not literals:
        return redacted

    def _walk(node: Any, path: str) -> Any:
        if isinstance(node, dict):
            for key in list(node):
                child = f"{path}.{key}" if path else str(key)
                if not path and str(key) == "export_integrity":
                    continue
                node[key] = _walk(node[key], child)
            return node
        if isinstance(node, list):
            for idx, item in enumerate(node):
                node[idx] = _walk(item, f"{path}[{idx}]")
            return node
        if isinstance(node, str):
            new = _redact_leaf(node, literals)
            if new != node:
                redacted.append(path)
            return new
        return node

    _walk(bundle, "")
    return redacted


def count_masked_fields(bundle: dict[str, Any]) -> int:
    """Number of values in ``bundle`` that carry the mask sentinel (``export_integrity`` excluded)."""

    def _count(node: Any) -> int:
        if isinstance(node, dict):
            return sum(_count(v) for k, v in node.items() if k != "export_integrity")
        if isinstance(node, list):
            return sum(_count(v) for v in node)
        return 1 if node == _MASK else 0

    return _count(bundle)


def verify_credential_reference_preservation(bundle: dict[str, Any]) -> list[str]:
    """Ensure reference-like auth fields were not stripped to empty by mistake (export sanity)."""

    issues: list[str] = []
    for i, s in enumerate(bundle.get("sources") or []):
        if not isinstance(s, dict):
            continue
        auth = s.get("auth_json")
        if not isinstance(auth, dict):
            continue
        for key in _PRESERVED_AUTH_REFERENCE_KEYS:
            if key not in auth:
                continue
            val = auth.get(key)
            if val in (None, ""):
                continue
            if val == _MASK and key in ("oauth2_client_id", "iam_role_arn", "base_url"):
                issues.append(f"sources[{i}] auth_json.{key} must not be masked as a whole secret placeholder")
    return issues


def _ids_monotonic(ids: list[int | None]) -> bool:
    clean = [int(x) for x in ids if x is not None]
    return clean == sorted(clean)


def verify_deterministic_export_ordering(bundle: dict[str, Any]) -> list[str]:
    """Entity arrays should be ordered by ascending primary id for stable diffs."""

    issues: list[str] = []
    for key in ("connectors", "sources", "streams", "mappings", "enrichments", "destinations", "routes", "checkpoints"):
        rows = bundle.get(key) or []
        if not isinstance(rows, list) or not rows:
            continue
        ids: list[int | None] = []
        for r in rows:
            if isinstance(r, dict) and r.get("id") is not None:
                ids.append(int(r["id"]))
        if len(ids) > 1 and not _ids_monotonic(ids):
            issues.append(f"{key} is not ordered by ascending id")
    return issues


def build_export_integrity_report(
    bundle: dict[str, Any], *, known_secret_literals: list[str] | None = None
) -> dict[str, Any]:
    """Structured integrity block embedded in export JSON.

    ``secrets_masked`` is only True when both the key-name scan and the value scan (against the
    secret values the exporter read from storage) find nothing.
    """

    masking = [*verify_export_masking(bundle), *verify_no_secret_literals(bundle, known_secret_literals)]
    refs = verify_credential_reference_preservation(bundle)
    ordering = verify_deterministic_export_ordering(bundle)
    all_issues = [*masking, *refs, *ordering]
    hdr_issues = [m for m in masking if "headers[" in m]
    return {
        "secrets_masked": not masking,
        "masked_field_count": count_masked_fields(bundle),
        "value_scan_redactions": [],
        "webhook_headers_masked": not hdr_issues,
        "credential_references_ok": not refs,
        "deterministic_ordering_ok": not ordering,
        "issues": all_issues,
    }


def assert_bundle_json_roundtrip(bundle: dict[str, Any]) -> list[str]:
    """Dry-run friendly: bundle must JSON-serialize deterministically."""

    issues: list[str] = []
    try:
        json.dumps(bundle, sort_keys=True, default=str)
    except (TypeError, ValueError) as exc:
        issues.append(f"bundle JSON serialization failed: {exc}")
    return issues
