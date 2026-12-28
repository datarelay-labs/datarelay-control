#!/usr/bin/env python3
"""Read-only smoke of an independently authorized, installed strict BASE bundle.

Never install, start, repair, authenticate to, or reconfigure the product.
Use the existing signed-bundle verifier, native status admission and pinned
loopback HTTPS transport. The separately authorized host/execution context
and independent trust inputs are prerequisites, not created here.
"""
from __future__ import annotations

import argparse
import importlib.util
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tarfile

HERE = Path(__file__).resolve().parent
LIB = HERE / "lib"
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load_operator():
    sys.path.insert(0, str(LIB))
    spec = importlib.util.spec_from_file_location("native_smoke_operator", LIB / "operator-cli.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def strict_inventory(payload, document):
    require(document.get("publisher_key_ref") != "datarelay.fixture" and
            not document.get("release_ref", "").startswith("control.fixture."), "fixture publisher")
    require("runtime_profile" not in document, "optional profile outside BASE smoke")
    # The legacy verifier permits older signed layouts without the report.
    # Strict native release smoke never does; private fixture status is not
    # release eligibility, even when the package signature is valid.
    inventory = json.loads((payload / "sbom/component-inventory-validation.json").read_text())
    require(inventory.get("test_only") is False and
            inventory.get("private_fixture_admitted") is False and
            inventory.get("component_inventory_qualified") is True and
            inventory.get("python_lock_coverage") is True and
            inventory.get("unknown_python_licenses") == [] and
            inventory.get("unknown_npm_licenses") == [], "strict inventory not qualified")


def strict_identity(payload, document, expected_sha, expected_artifact):
    require(SHA.fullmatch(expected_sha) and DIGEST.fullmatch(expected_artifact), "invalid identity")
    require(document.get("artifact_sha256") == expected_artifact, "artifact digest differs")
    strict_inventory(payload, document)
    identity = json.loads((payload / "BUILD_IDENTITY.json").read_text())
    require(identity.get("git_sha") == expected_sha and identity.get("git_dirty") is False and
            identity.get("route_processing_canonical") is True and
            isinstance(identity.get("source_digest"), str) and
            DIGEST.fullmatch(identity["source_digest"]), "signed build identity differs")
    return identity["source_digest"]


def read_health(connect, path):
    connection = connect()
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        body = response.read(1048577)
        require(response.status == 200 and len(body) <= 1048576, "public health failed")
        value = json.loads(body)
        require(type(value) is dict and value.get("status") == "ok", "unhealthy response")
        return value
    finally:
        connection.close()


def validate_live(ready, expected_sha, digest):
    identity = ready.get("build_identity")
    require(type(identity) is dict and identity.get("git_sha") == expected_sha and
            identity.get("git_dirty") is False and identity.get("identity_file_present") is True and
            identity.get("source_digest") == digest and identity.get("live_source_digest") == digest and
            identity.get("route_processing_canonical") is True and
            ready.get("status") == "ok" and ready.get("route_processing_enabled") is True,
            "live build identity differs")


def observe(operator, args, expected_sha, expected_artifact, workspace):
    original = operator.verify_bundle(args.bundle, workspace / "original", args)
    active = None
    if getattr(args, "active_bundle", None) is not None:
        # The original installation and active upgrade are different roles.
        # Bind the original receipt via the same existing public status path;
        # only the active verified artifact can satisfy the expected digest.
        strict_inventory(original[0], original[1])
        active = operator.verify_bundle(args.active_bundle, workspace / "active", args)
    payload, doc, _, _ = active if active is not None else original
    digest = strict_identity(payload, doc, expected_sha, expected_artifact)
    def installed():
        code, result = operator.dispatch(args, original, active, None)
        require(code == 0 and result.get("status") == "ALREADY_INSTALLED" and
                result.get("changed") is False, "installed artifact not admitted")
    installed()
    host = operator.host
    plan = host.original_install_plan(host.ROOT, host.STATE)
    _, connect = host.nginx.local_https_connection(port=plan["https_port"],
        server_name=plan["server_name"], cert=host.ROOT / ".install-tls.crt")
    read_health(connect, "/health/live")
    validate_live(read_health(connect, "/health/ready"), expected_sha, digest)
    validate_live(read_health(connect, "/health"), expected_sha, digest)
    installed()
    return {"status": "PASS", "scope": "native-installed-public-smoke", "git_sha": expected_sha,
            "artifact_sha256": expected_artifact, "source_digest": digest,
            "signed_artifact_admitted": True, "tls_verified": True, "formal_user_e2e_qualified": False,
            "release_authorized": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-sha", required=True)
    parser.add_argument("--expected-artifact-sha256", required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--active-bundle", type=Path)
    parser.add_argument("--trusted-public-key", type=Path, required=True)
    parser.add_argument("--expected-public-key-sha256", required=True)
    parser.add_argument("--expected-publisher", required=True)
    parser.add_argument("--database-url-file", type=Path)
    args = parser.parse_args(argv)
    if (os.geteuid() != 0 or not SHA.fullmatch(args.expected_sha) or
            not DIGEST.fullmatch(args.expected_artifact_sha256) or
            not DIGEST.fullmatch(args.expected_public_key_sha256) or
            args.expected_publisher == "datarelay.fixture"):
        parser.exit(3, "NATIVE_PUBLIC_SMOKE=REFUSED: strict installed-host admission required\n")
    operator = load_operator()
    # Reuse the public read-only parser and its validation, no effect parser.
    status_args = ["status", "--bundle", str(args.bundle), "--trusted-public-key", str(args.trusted_public_key),
        "--expected-public-key-sha256", args.expected_public_key_sha256,
        "--expected-publisher", args.expected_publisher]
    if args.active_bundle is not None:
        status_args += ["--active-bundle", str(args.active_bundle)]
    if args.database_url_file is not None:
        status_args += ["--database-url-file", str(args.database_url_file)]
    public_parser = operator.parser()
    admitted = public_parser.parse_args(status_args)
    operator.validate_options(public_parser, admitted)
    try:
        with tempfile.TemporaryDirectory(prefix="native-public-smoke-") as directory:
            result = observe(operator, admitted, args.expected_sha, args.expected_artifact_sha256, Path(directory))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError,
            http.client.HTTPException, tarfile.TarError, operator.tx.RecoveryRequired):
        parser.exit(4, "NATIVE_PUBLIC_SMOKE=FAIL: signed artifact or installed identity/health not verified\n")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
