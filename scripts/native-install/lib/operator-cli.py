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


# Internal contract, not a public effect-enablement switch. The executable
# entrypoint only registers READ_OPERATIONS. Qualification can exercise the
# internal parser/dispatcher with disposable-host adapters.
READ_OPERATIONS = ("status", "history", "rollback-plan", "recovery-plan", "uninstall-plan", "uninstall-status", "purge-plan", "purge-status", "retained-reinstall-plan", "retained-reinstall-status")
# Confirmation, required writer exclusion, bundle roles, additional options.
EFFECTS = {
    "install": ("INSTALL", False, (), ("expected_plan_sha256", "database_mode", "http_port", "https_port", "pg_port", "server_name")),
    "recover-install": ("RECOVER", False, (), ()),
    "backup": (None, False, ("active",), ("with_config",)),
    "repair-current": ("REPAIR", False, ("active",), ()),
    "repair-units": ("REPAIR", False, ("active",), ()),
    "repair-runtime": ("REPAIR", False, ("active",), ()),
    "upgrade-stage": ("UPGRADE", False, ("active", "candidate"), ()),
    "upgrade": ("UPGRADE", True, ("active", "candidate"), ("allow_package_changes", "external_recovery_identity")),
    "upgrade-reconcile": ("UPGRADE", False, ("active", "candidate"), ("expected_receipt_sha256",)),
    "package-recover": ("RECOVER", True, ("active", "candidate"), ("expected_receipt_sha256",)),
    "package-reconcile": ("RECOVER", False, ("active", "candidate"), ("expected_receipt_sha256",)),
    "restore": ("RESTORE", True, ("active",), ("dump",)),
    "restore-reconcile": ("RESTORE", False, ("active",), ()),
    "rollback": ("ROLLBACK", True, ("active", "target"), ("expected_plan_sha256", "receipt")),
    "rollback-external-prepare": ("ROLLBACK", True, ("active", "target"), ("expected_plan_sha256", "receipt")),
    "rollback-external-resume": ("ROLLBACK", True, ("active", "target"), ("expected_receipt_sha256",)),
    "rollback-reconcile": ("ROLLBACK", False, ("active", "target"), ("expected_plan_sha256",)),
    "recovery-prepare": ("RECOVER", True, ("active", "candidate"), ("expected_receipt_sha256", "expected_plan_sha256")),
    "recovery-restore": ("RESTORE", True, ("active", "candidate"), ("expected_receipt_sha256",)),
    "recovery-complete": ("RECOVER", True, ("active", "candidate"), ("expected_receipt_sha256",)),
    "recovery-reconcile": ("RECOVER", False, ("active", "candidate"), ("expected_receipt_sha256",)),
    "retention-archive": (None, False, ("active",), ("expected_receipt_sha256",)),
    "retention-prune": ("PRUNE", False, ("active",), ("expected_receipt_sha256",)),
    "retention-reconcile": ("PRUNE", False, ("active",), ("expected_receipt_sha256",)),
    "uninstall": ("UNINSTALL", False, ("active",), ("expected_plan_sha256",)),
    "uninstall-reconcile": ("UNINSTALL", False, (), ("expected_receipt_sha256",)),
    "purge": (None, True, (), ("expected_plan_sha256", "confirm_purge")),
    "purge-reconcile": (None, True, (), ("expected_receipt_sha256", "confirm_purge")),
    "archive-purge": ("ARCHIVE", False, (), ("expected_receipt_sha256",)),
    "retained-reinstall-stage": ("REINSTALL", True, ("active",), ("expected_plan_sha256",)),
    "retained-reinstall-reconcile": ("REINSTALL", True, ("active",), ("expected_receipt_sha256",)),
    "retained-reinstall-activate": ("REINSTALL", True, ("active",), ("expected_receipt_sha256",)),
    "retained-activation-reconcile": ("REINSTALL", True, ("active",), ("expected_receipt_sha256",)),
}
REQUIRED_OPTIONS = {"expected_receipt_sha256", "expected_plan_sha256", "dump"}
EFFECT_OPTIONS = set().union(*(set(entry[3]) for entry in EFFECTS.values()))


def parser(*, effect_contract=False):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("operation", choices=(*READ_OPERATIONS, *EFFECTS) if effect_contract else READ_OPERATIONS)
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
    if effect_contract:
        p.add_argument("--candidate-bundle", type=Path)
        p.add_argument("--confirm")
        p.add_argument("--confirm-purge")
        p.add_argument("--writers-quiesced", action="store_true")
        p.add_argument("--expected-plan-sha256")
        p.add_argument("--dump")
        p.add_argument("--with-config", action="store_true")
        p.add_argument("--allow-package-changes", action="store_true")
        p.add_argument("--external-recovery-identity", action="store_true")
        p.add_argument("--database-mode", choices=("dedicated", "external"))
        for port in ("http", "https", "pg"):
            p.add_argument("--"+port+"-port", type=int)
        p.add_argument("--server-name")
    return p


def validate_options(p, args):
    operation = args.operation
    if operation in EFFECTS:
        confirmation, writers, roles, options = EFFECTS[operation]
        if confirmation and args.confirm != confirmation or writers and not args.writers_quiesced:
            p.exit(10, "NATIVE_OPERATOR=REFUSED: required confirmation or writer exclusion missing\n")
        if "confirm_purge" in options:
            import socket
            if args.confirm_purge!=socket.gethostname():
                p.exit(10,"NATIVE_OPERATOR=REFUSED: exact hostname confirmation required\n")
        if not confirmation and args.confirm is not None or not writers and args.writers_quiesced:
            p.error("unexpected confirmation or writer exclusion")
        for role in ("active", "target", "candidate"):
            supplied = getattr(args, role+"_bundle", None)
            if supplied is not None and role not in roles:
                p.error("unexpected bundle role")
            if role == "candidate" and role in roles and supplied is None:
                p.error("candidate bundle required")
        if args.external_dba:
            p.error("external DBA option is only used by rollback-plan")
        for option in EFFECT_OPTIONS:
            value = getattr(args, option, None)
            if value is not None and value is not False and option not in options:
                p.error("option not applicable to this operation")
            if option in options and option in REQUIRED_OPTIONS and not value:
                p.error("required operation input missing")
    else:
        if operation != "rollback-plan" and (args.target_bundle or args.receipt or args.external_dba):
            p.error("rollback options require rollback-plan")
        if operation not in ("status", "rollback-plan", "uninstall-plan", "retained-reinstall-plan") and args.active_bundle:
            p.error("active bundle is not used by this operation")
        if operation == "recovery-plan":
            if not args.expected_receipt_sha256:
                p.error("recovery-plan requires an exact receipt SHA-256")
        elif args.expected_receipt_sha256:
            p.error("receipt SHA-256 is only used by recovery-plan")
        if any(getattr(args,name,None) not in (None,False) for name in
               (*(EFFECT_OPTIONS-{"receipt","expected_receipt_sha256"}), "candidate_bundle","confirm","writers_quiesced")):
            p.error("effect options not applicable to read-only commands")
    for name in ("expected_receipt_sha256", "expected_plan_sha256"):
        value = getattr(args,name,None)
        if value is not None and not tx.DIGEST.fullmatch(value):
            p.error("invalid SHA-256 input")
    for name in ("dump", "receipt"):
        value = getattr(args,name,None)
        if value is not None and (Path(value).name != value or value in ("", ".", "..")):
            p.error("archive or receipt basename required")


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


def require_base_lifecycle(*bundles):
    # Inactive optional release preparation is separate from the current
    # qualified base host lifecycle. Reject every bundle role before effects.
    for bundle in bundles:
        if bundle is not None and install_plan.verifier.profile_evidence(bundle[1]):
            raise tx.RecoveryRequired("optional MCP host lifecycle not qualified")


def dispatch(args, original, active, target):
    require_base_lifecycle(original, active, target)
    payload, doc, workspace, trust = original
    if args.operation=="retained-reinstall-status":
        plan=host.uninstall_original_plan(host.ROOT,doc,retained_stage=True)
    else:
        plan = (host.uninstall_original_plan(host.ROOT,doc) if args.operation in ("uninstall-status","purge-plan","purge-status","retained-reinstall-plan")
                else host.original_install_plan(host.ROOT,host.STATE))
    backend = host.FreshHost(payload, workspace, doc, plan, trust,
                             database_url=database_url(args.database_url_file, plan["mode"]))
    if args.operation=="uninstall-status":
        return result_code(backend.uninstall_status())
    if args.operation=="retained-reinstall-status":
        return result_code(backend.retained_reinstall_status())
    if args.operation=="retained-reinstall-plan":
        inputs={} if active is None else dict(active_payload=active[0],active_doc=active[1],active_workspace=active[2])
        return 0,backend.plan_retained_reinstall(**inputs)
    if args.operation=="purge-plan":
        return 0,backend.plan_purge()
    if args.operation=="purge-status":
        return result_code(backend.purge_status())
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
    if args.operation == "uninstall-plan":
        options={} if active is None else dict(active_payload=active[0],
            active_doc=active[1],active_workspace=active[2])
        return 0,backend.plan_uninstall(**options)
    if args.operation == "rollback-plan":
        options = {} if active is None else dict(active_payload=active[0],
            active_doc=active[1], active_workspace=active[2])
        if target is not None:
            options.update(target_payload=target[0], target_doc=target[1], target_workspace=target[2])
        return 0, backend.plan_rollback(receipt_name=args.receipt, external_dba=args.external_dba, **options)
    return 0, backend.plan_uncertain_upgrade_recovery(expected_receipt_sha256=args.expected_receipt_sha256)


def result_code(result):
    """Only known backend terminal or explicit handoff states are accepted."""
    if type(result) is int:
        if result not in (0, 5, 6):
            raise tx.RecoveryRequired("unexpected lifecycle exit")
        return result, {"status": {0:"SUCCESS",5:"ROLLED_BACK",6:"RECOVERY_REQUIRED"}[result]}
    if not isinstance(result,dict):
        raise tx.RecoveryRequired("unexpected lifecycle result")
    status=result.get("status")
    if status in ("VERSION_REFUSED","UPGRADE_REQUIRED"):
        return 2,result
    if status=="RECOVERY_REQUIRED":
        return 6,result
    if status in ("AWAITING_DBA","AWAITING_EXPLICIT_RESTORE","AWAITING_RESOURCE_RECOVERY"):
        return 6,result
    if status in ("ALREADY_INSTALLED","REPAIRED","PREPARED","RESTORED","ALREADY_RESTORED",
                  "RECOVERED","EVIDENCE_ARCHIVED","RETIRED","NOOP","BACKED_UP","UNINSTALLED","PURGED","STAGED","REINSTALLED"):
        return 0,result
    raise tx.RecoveryRequired("unrecognized lifecycle result")


def dispatch_effect(args, original, active, target, candidate):
    """Internal qualification contract; never invoked by the public executable."""
    require_base_lifecycle(original, active, target, candidate)
    payload,doc,workspace,trust=original
    op=args.operation
    if op not in EFFECTS:
        raise ValueError("not an effect operation")
    # Direct callers cannot skip the same exact option and confirmation checks.
    validate_options(parser(effect_contract=True),args)
    for role,verified in (("active",active),("target",target),("candidate",candidate)):
        if (getattr(args,role+"_bundle",None) is None)!=(verified is None):
            raise ValueError("verified bundle role differs")
    if op=="install":
        mode=args.database_mode or "dedicated"
        plan=install_plan.fresh_host_plan(payload,workspace,http=args.http_port if args.http_port is not None else 18080,
            https=args.https_port if args.https_port is not None else 18443,
            pg=args.pg_port if args.pg_port is not None else 55433,
            server_name=args.server_name if args.server_name is not None else "_",mode=mode)
        install_plan.verifier.require_profile_binding(plan, doc)
        if host.plan_digest(plan)!=args.expected_plan_sha256:
            raise tx.RecoveryRequired("approved install plan changed")
    elif op=="recover-install":
        plan=host.interrupted_install_plan(host.ROOT,doc)
    elif op in ("retained-reinstall-reconcile","retained-reinstall-activate","retained-activation-reconcile"):
        plan=host.uninstall_original_plan(host.ROOT,doc,retained_stage=True)
    elif op in ("uninstall-reconcile","purge","purge-reconcile","archive-purge","retained-reinstall-stage"):
        plan=host.uninstall_original_plan(host.ROOT,doc)
    else:
        plan=host.original_install_plan(host.ROOT,host.STATE)
    backend=host.FreshHost(payload,workspace,doc,plan,trust,
        database_url=database_url(args.database_url_file,plan["mode"]))
    if op=="install":
        return result_code(backend.execute())
    if op=="uninstall-reconcile":
        return result_code(backend.reconcile_uninstall(expected_receipt_sha256=args.expected_receipt_sha256,confirm=args.confirm))
    if op in ("retained-reinstall-activate","retained-activation-reconcile"):
        source={} if active is None else dict(active_payload=active[0],active_doc=active[1],
            active_workspace=active[2],active_trust=active[3])
        return result_code(backend.activate_retained_reinstall(expected_receipt_sha256=args.expected_receipt_sha256,
            confirm=args.confirm,writers_quiesced=args.writers_quiesced,reconcile=op=="retained-activation-reconcile",**source))
    if op in ("retained-reinstall-stage","retained-reinstall-reconcile"):
        source={} if active is None else dict(active_payload=active[0],active_doc=active[1],active_workspace=active[2])
        if op=="retained-reinstall-stage":
            if active is not None:
                source["active_trust"]=active[3]
            return result_code(backend.stage_retained_reinstall(expected_plan_sha256=args.expected_plan_sha256,
                confirm=args.confirm,writers_quiesced=args.writers_quiesced,**source))
        return result_code(backend.reconcile_retained_stage(expected_receipt_sha256=args.expected_receipt_sha256,
            confirm=args.confirm,writers_quiesced=args.writers_quiesced,**source))
    if op=="archive-purge":
        return result_code(backend.archive_completed_purge(expected_receipt_sha256=args.expected_receipt_sha256,confirm=args.confirm))
    if op=="purge":
        return result_code(backend.execute_purge(expected_plan_sha256=args.expected_plan_sha256,
            confirm_purge=args.confirm_purge,writers_quiesced=args.writers_quiesced))
    if op=="purge-reconcile":
        return result_code(backend.reconcile_purge(expected_receipt_sha256=args.expected_receipt_sha256,
            confirm_purge=args.confirm_purge,writers_quiesced=args.writers_quiesced))
    state=backend.read()
    if (state.get("version")!=doc["version"] or state.get("artifact_sha256")!=doc["artifact_sha256"]
            or state.get("plan_sha256")!=host.plan_digest(plan)):
        raise tx.RecoveryRequired("original bundle identity differs")
    if op=="recover-install":
        return result_code(backend.recover())
    source={} if active is None else dict(active_payload=active[0],active_doc=active[1],active_workspace=active[2])
    target_options={} if target is None else dict(target_payload=target[0],target_doc=target[1],target_workspace=target[2])
    approved=dict(confirm=args.confirm,writers_quiesced=args.writers_quiesced)
    receipt=dict(expected_receipt_sha256=args.expected_receipt_sha256)
    plan_binding=dict(expected_plan_sha256=args.expected_plan_sha256)
    if op=="uninstall":
        return result_code(backend.execute_uninstall(confirm=args.confirm,**plan_binding,**source))
    if op=="backup":
        inputs={} if active is None else dict(candidate_payload=active[0],candidate_doc=active[1],candidate_workspace=active[2])
        archive=backend.backup_installed(with_config=args.with_config,**inputs)
        return result_code({"status":"BACKED_UP","archive":archive})
    repairs={"repair-current":"repair_current","repair-units":"repair_unit_files",
             "repair-runtime":"repair_runtime"}
    if op in repairs:
        return result_code(getattr(backend,repairs[op])(**source))
    if op=="restore":
        return result_code(backend.restore_installed(args.dump,**approved,**source))
    if op=="restore-reconcile":
        return result_code(backend.reconcile_restore(confirm=args.confirm,**source))
    if op.startswith("rollback"):
        if op=="rollback":
            result=backend.execute_rollback(receipt_name=args.receipt,**plan_binding,**approved,**source,**target_options)
        elif op=="rollback-external-prepare":
            result=backend.prepare_external_rollback(receipt_name=args.receipt,**plan_binding,**approved,**source,**target_options)
        elif op=="rollback-external-resume":
            result=backend.resume_external_rollback(**receipt,**approved,**source,**target_options)
        else:
            result=backend.reconcile_rollback(confirm=args.confirm,**plan_binding,**source,**target_options)
        return result_code(result)
    if op.startswith("retention"):
        inputs=dict(active_payload=source.get("active_payload"),active_doc=source.get("active_doc"),
                    active_workspace=source.get("active_workspace"),expected_history_sha256=args.expected_receipt_sha256)
        if op=="retention-archive":
            return result_code(backend.archive_retention_evidence(**inputs))
        return result_code(backend.execute_release_retention(confirm=args.confirm,reconcile=op=="retention-reconcile",**inputs))
    if candidate is None:
        raise ValueError("verified candidate required")
    cp,cd,cw,ct=candidate
    if op=="upgrade-stage":
        result=backend.prepare_upgrade(cp,cd,ct,cw,**source)
    elif op=="upgrade":
        result=backend.execute_prepared_upgrade(cp,cd,cw,**approved,allow_package_changes=args.allow_package_changes,
            external_recovery_identity=args.external_recovery_identity,**source)
    elif op=="upgrade-reconcile":
        result=backend.reconcile_upgrade(cp,cd,cw,confirm=args.confirm,**receipt,**source)
    elif op in ("package-recover","package-reconcile"):
        result=backend.recover_upgrade_packages(cp,cd,cw,**approved,**receipt,reconcile=op=="package-reconcile",**source)
    elif op=="recovery-prepare":
        result=backend.prepare_uncertain_upgrade_recovery(cp,cd,cw,**approved,**receipt,**plan_binding,**source)
    elif op=="recovery-restore":
        result=backend.restore_uncertain_upgrade_database(cp,cd,cw,**approved,**receipt,**source)
    elif op=="recovery-complete":
        result=backend.complete_uncertain_upgrade_recovery(cp,cd,cw,**approved,**receipt,**source)
    elif op=="recovery-reconcile":
        result=backend.reconcile_uncertain_upgrade_recovery(cp,cd,cw,confirm=args.confirm,**receipt,**source)
    else:
        raise ValueError("unknown effect operation")
    return result_code(result)


def _run(argv=None, *, effect_contract=False):
    """Shared parser/verification pipeline; effects are internal test contract only."""
    p = parser(effect_contract=effect_contract)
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
            candidate_path = getattr(args,"candidate_bundle",None)
            candidate = verify_bundle(candidate_path, workspace / "candidate", args) if candidate_path else None
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            tx.report_failure("bundle-verification", exc)
            p.exit(4, "NATIVE_OPERATOR=FAIL: bundle verification failed\n")
        try:
            if args.operation in EFFECTS:
                if not effect_contract:
                    raise tx.RecoveryRequired("effect contract is not qualified")
                code,result=dispatch_effect(args,original,active,target,candidate)
            else:
                code,result=dispatch(args,original,active,target)
        except (tx.RecoveryRequired, OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            tx.report_failure("lifecycle-admission", exc)
            p.exit(6, "NATIVE_OPERATOR=RECOVERY_REQUIRED: lifecycle admission failed\n")
        print(json.dumps(result, sort_keys=True))
        return code


def main(argv=None):
    # No public flag, environment override or host heuristic enables effects.
    return _run(argv, effect_contract=False)


if __name__ == "__main__":
    raise SystemExit(main())
