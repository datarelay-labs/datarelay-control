"""Bind explicit optional config to an authenticated sealed candidate.

Internal read-only primitive, called only after authenticated extraction and
inactive preparation. It does not select a live host, publish configuration,
activate a unit, provision schema, or authorize a lifecycle transition.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import unquote, urlsplit

import install_database as database
import install_transaction as tx


def https_issuer(plan):
    name, port = plan["server_name"], plan["https_port"]
    if (type(name) is not str or len(name) > 253 or name != name.lower()
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                       for label in name.split("."))
            or type(port) is not int or not 1 <= port <= 65535):
        raise ValueError("MCP requires explicit canonical HTTPS server name and port")
    return "https://" + name + (":" + str(port) if port != 443 else "")


def protected_configuration(path):
    path = Path(path).absolute()
    tx.protected_dir(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError("MCP operator configuration must be a protected private file")
        raw = stream.read(8193)
        after = os.fstat(stream.fileno())
        identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if (identity != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                or not 0 < len(raw) <= 8192):
            raise ValueError("MCP operator configuration changed or exceeds limit")
        return raw, identity


def admit(release, payload, doc, plan, *, expected_tree_sha256, config, operator_config,
          expected_revision, verifier, sealed_tree_digest):
    """Return only read-only facts; no live effect or implicit enable."""
    if (not tx.DIGEST.fullmatch(expected_tree_sha256)
            or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", expected_revision)):
        raise ValueError("invalid MCP candidate identity")
    issuer = https_issuer(plan)
    def verify_candidate():
        tx.protected_dir(payload)
        verifier.verify_inventory(payload)
        profile = verifier.runtime_profile(payload)
        verifier.require_profile_binding(profile, doc)
        verifier.require_profile_binding(profile, plan)
        if profile.get("runtime_profile") != "mcp":
            raise ValueError("explicit MCP candidate required")
        if (release.name != doc["version"] or sealed_tree_digest(release) != expected_tree_sha256
                or verifier.hash_file(release / "SHA256SUMS") != verifier.hash_file(payload / "release/SHA256SUMS")):
            raise ValueError("sealed MCP candidate differs")
        return profile, verifier.hash_file(payload / "SHA256SUMS")
    profile, payload_digest = verify_candidate()
    raw, identity = protected_configuration(operator_config)
    values = database.read_config(release, config)
    if (values.get("APP_ENV") != "production" or values.get("REQUIRE_AUTH") != "true"
            or values.get("AUTH_DEV_HEADER_TRUST") != "false"
            or any(values.get(key) for key in ("GDC_HOST_DATABASE_URL", "DEV_DATABASE_URL", "TEST_DATABASE_URL"))):
        raise ValueError("MCP requires exact native authenticated database configuration")
    url = urlsplit(values["DATABASE_URL"])
    catalog, role = unquote(url.path[1:]), unquote(url.username)
    if not catalog or not role or any(ord(c) < 32 for c in catalog + role):
        raise ValueError("invalid MCP database identity")
    digest = hashlib.sha256(raw).hexdigest()
    result = database.app_command(release, config,
        ["-m", "app.native_mcp.install_admission", "--issuer", issuer,
         "--catalog", catalog, "--role", role, "--revision", expected_revision],
        data=raw.decode("utf-8"), expected_values=values, timeout=45)
    if result.returncode or len(result.stdout) > 4096:
        raise tx.RecoveryRequired("MCP candidate configuration or schema admission refused")
    observed = json.loads(result.stdout, object_pairs_hook=verifier.unique)
    expected = {"configuration_sha256": digest, "issuer": issuer, "catalog": catalog,
                "role": role, "revision": expected_revision, "schema_version": 1}
    if (not isinstance(observed, dict) or set(observed) != set(expected) | {"database_oid", "server_version"}
            or any(observed[k] != v for k, v in expected.items())
            or type(observed["schema_version"]) is not int
            or type(observed["database_oid"]) is not int or observed["database_oid"] <= 0
            or type(observed["server_version"]) is not int
            or not 160000 <= observed["server_version"] < 170000):
        raise tx.RecoveryRequired("MCP candidate admission evidence differs")
    if (protected_configuration(operator_config) != (raw, identity)
            or database.read_config(release, config) != values
            or verify_candidate() != (profile, payload_digest)):
        raise tx.RecoveryRequired("MCP candidate admission inputs changed")
    return {**profile, **observed, "release_tree_sha256": expected_tree_sha256,
            "artifact_sha256": doc["artifact_sha256"], "payload_inventory_sha256": payload_digest,
            "plan_sha256": hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "product_configuration_sha256": hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "installation_authorized": False}
