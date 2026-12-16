#!/usr/bin/env python3
"""Authenticated native lifecycle observation and planning.

Effectful public commands remain gated on disposable-host qualification.
Reuse the canonical bundle verifier, original plan and host backend.
Never print database credentials or exception/command output.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile

import install_host as host
import install_transaction as tx

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("native_install_plan", HERE / "install-plan.py")
install_plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install_plan)


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("operation", choices=("status", "history", "rollback-plan", "recovery-plan"))
    p.add_argument("--bundle", required=True, type=Path, help="Original installed release bundle")
    p.add_argument("--trusted-public-key", required=True, type=Path)
    p.add_argument("--expected-public-key-sha256", required=True)
    p.add_argument("--expected-publisher", required=True)
    p.add_argument("--active-bundle", type=Path)
    p.add_argument("--target-bundle", type=Path)
    p.add_argument("--database-url-file", type=Path, help="External mode only; protected root-owned 0600 file")
    p.add_argument("--receipt")
    p.add_argument("--expected-receipt-sha256")
    p.add_argument("--external-dba", action="store_true")
    return p


def validate_options(p, args):
    if args.operation != "rollback-plan" and (args.target_bundle or args.receipt or args.external_dba):
        p.error("rollback options require rollback-plan")
    if args.operation not in ("status", "rollback-plan") and args.active_bundle:
        p.error("active bundle is not used by this operation")
    if args.operation == "recovery-plan":
        if not args.expected_receipt_sha256 or not tx.DIGEST.fullmatch(args.expected_receipt_sha256):
            p.error("recovery-plan requires an exact receipt SHA-256")
    elif args.expected_receipt_sha256:
        p.error("receipt SHA-256 is only used by recovery-plan")


def verify_bundle(path, workspace, args):
    workspace.mkdir(mode=0o700)
    archive, manifest, signature = install_plan.package_files(path.absolute())
    trust = dict(archive=archive, manifest=manifest, signature=signature,
                 key=args.trusted_public_key.absolute(), pin=args.expected_public_key_sha256,
                 publisher=args.expected_publisher)
    payload = workspace / "verified"
    doc = install_plan.verifier.verify(out=payload, **trust)
    return payload, doc, workspace, trust


def database_url(path, mode):
    if mode == "dedicated":
        if path is not None:
            raise ValueError("unexpected database URL for dedicated mode")
        return None
    if path is None:
        raise ValueError("external mode requires protected database URL file")
    path = path.absolute()
    install_plan.verifier.reject_links(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError("untrusted database URL file")
        data = stream.read(8193)
    if len(data) > 8192:
        raise ValueError("database URL file too large")
    url = data.decode().rstrip("\n")
    if not url or any(c.isspace() for c in url):
        raise ValueError("invalid database URL file")
    return url


def dispatch(args, original, active, target):
    payload, doc, workspace, trust = original
    plan = host.original_install_plan(host.ROOT, host.STATE)
    backend = host.FreshHost(payload, workspace, doc, plan, trust,
                             database_url=database_url(args.database_url_file, plan["mode"]))
    # Bind the original signed identity for every operation, even recovery-plan.
    # The underlying backend independently re-admits its exact receipt under lock.
    state = backend.read()
    if (state.get("version") != doc["version"] or state.get("artifact_sha256") != doc["artifact_sha256"]
            or state.get("plan_sha256") != host.plan_digest(plan)):
        raise tx.RecoveryRequired("original bundle identity differs")
    if args.operation == "history":
        return 0, {"status": "HISTORY", **backend.upgrade_version_history()}
    if args.operation == "status":
        options = {} if active is None else dict(candidate_payload=active[0],
            candidate_doc=active[1], candidate_workspace=active[2])
        result = backend.reinstall_admission(**options)
        return (0 if result["status"] == "ALREADY_INSTALLED" else 6), result
    if args.operation == "rollback-plan":
        options = {} if active is None else dict(active_payload=active[0],
            active_doc=active[1], active_workspace=active[2])
        if target is not None:
            options.update(target_payload=target[0], target_doc=target[1], target_workspace=target[2])
        return 0, backend.plan_rollback(receipt_name=args.receipt, external_dba=args.external_dba, **options)
    return 0, backend.plan_uncertain_upgrade_recovery(expected_receipt_sha256=args.expected_receipt_sha256)


def main(argv=None):
    p = parser()
    args = p.parse_args(argv)
    validate_options(p, args)
    if os.geteuid() != 0:
        p.exit(3, "NATIVE_OPERATOR=REFUSED: root admission required\n")
    with tempfile.TemporaryDirectory(prefix="native-operator-") as directory:
        workspace = Path(directory)
        try:
            original = verify_bundle(args.bundle, workspace / "original", args)
            active = verify_bundle(args.active_bundle, workspace / "active", args) if args.active_bundle else None
            target = verify_bundle(args.target_bundle, workspace / "target", args) if args.target_bundle else None
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            p.exit(4, "NATIVE_OPERATOR=FAIL: bundle verification failed\n")
        try:
            code, result = dispatch(args, original, active, target)
        except (tx.RecoveryRequired, OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError):
            p.exit(6, "NATIVE_OPERATOR=RECOVERY_REQUIRED: lifecycle admission failed\n")
        print(json.dumps(result, sort_keys=True))
        return code


if __name__ == "__main__":
    raise SystemExit(main())
