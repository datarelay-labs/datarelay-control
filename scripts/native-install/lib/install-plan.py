#!/usr/bin/env python3
"""Native install admission: verified bundle plus read-only fresh-host plan.

This entrypoint has no package application or service activation capability.
A dry run writes only its private temporary verification workspace.
"""
from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import grp
import pwd
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


verifier = module("native_verify_bundle", HERE / "verify-bundle.py")
apt_plan = module("native_apt_plan", HERE / "apt-plan.py")
API_PORT = 18000
MIN_DISK = 5 * 1024**3


def reserved_ports(release):
    # Read the existing signed product constant without importing application
    # modules or executing any package code in the pre-venv admission phase.
    source = release / "app/platform_admin/network_config.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "RESERVED_PLATFORM_PORTS"
                for target in node.targets):
            call = node.value
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id == "frozenset" and len(call.args) == 1
                    and not call.keywords):
                value = ast.literal_eval(call.args[0])
                if isinstance(value, set) and all(type(p) is int and 1 <= p <= 65535 for p in value):
                    return value
    raise ValueError("signed release has no recognized reserved port contract")


def parse_listeners(text):
    result = {}
    for line in text.splitlines():
        fields = line.split(None, 5)
        if len(fields) < 5 or fields[0] != "LISTEN":
            raise ValueError("unrecognized socket observation")
        port = fields[3].rsplit(":", 1)[-1]
        if not port.isdecimal():
            raise ValueError("unrecognized listening port")
        names = set(re.findall(r'\("([^"]+)",pid=', fields[5] if len(fields) == 6 else ""))
        result.setdefault(int(port), []).append(names)
    return result


def check_ports(*, http, https, pg, name, reserved, listeners, cluster_ports, mode="dedicated"):
    if mode not in ("dedicated", "external"):
        raise ValueError("invalid database mode")
    # pg is a nominal renderer setting in external mode, not a listener.
    ports = (http, https, pg, API_PORT)
    if any(type(p) is not int or not 1 <= p <= 65535 for p in ports) or len(set(ports)) != 4:
        raise ValueError("invalid or overlapping native ports")
    if set(ports[:3]) & reserved:
        raise ValueError("reserved platform port selected")
    if not re.fullmatch(r"_|[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", name):
        raise ValueError("invalid server name")
    if (mode == "dedicated" and (pg in cluster_ports or listeners.get(pg))) or listeners.get(API_PORT):
        raise ValueError("PostgreSQL or API port already in use")
    shared = []
    for port in (http, https):
        owners = listeners.get(port, [])
        if owners:
            if name == "_" or any(row != {"nginx"} for row in owners):
                raise ValueError("occupied proxy port without specific nginx sharing admission")
            shared.append(port)
    return shared


def read_command(args):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=20).stdout


def fresh_host_plan(payload, workspace, *, http, https, pg, server_name, mode="dedicated"):
    if mode not in ("dedicated", "external"):
        raise ValueError("invalid database mode")
    if os.geteuid() != 0:
        raise ValueError("host admission requires root for authoritative socket observations")
    subprocess.run(["bash", str(HERE.parent / "preflight.sh")], check=True,
                   capture_output=True, text=True, timeout=20)
    # Use the same canonical parent admission as the effectful backend.
    # Do not change host ownership or permissions to make a plan pass.
    import install_transaction as tx
    tx.protected_dir(Path("/opt"))
    tx.protected_dir(Path("/var/lib"))
    for path in (Path("/opt/datarelay-control"), Path("/opt/.datarelay-control-uninstall"),
                 Path("/etc/datarelay-control"),
                 Path("/var/lib/datarelay-control"), Path("/run/datarelay-control"),
                 Path("/var/lib/datarelay-control-logs"), Path("/var/log/datarelay-control"),
                 Path("/etc/nginx/conf.d/datarelay-control.conf"),
                 Path("/etc/tmpfiles.d/datarelay-control.conf")):
        if path.exists() or path.is_symlink():
            raise ValueError("existing product state requires repair or upgrade admission")
    if mode == "dedicated" and any(p.exists() or p.is_symlink() for p in (
            Path("/etc/postgresql/16/drcontrol"), Path("/var/lib/postgresql/16/drcontrol"))):
        raise ValueError("dedicated cluster already exists")
    for lookup in (pwd.getpwnam, grp.getgrnam):
        try:
            lookup("datarelay-control")
        except KeyError:
            pass
        else:
            raise ValueError("existing product service identity requires reconciliation")
    if list(Path("/etc/systemd/system").glob("datarelay-control-*")) or (
            Path("/etc/systemd/system/datarelay-control.target").exists()
            or Path("/etc/systemd/system/datarelay-control.target").is_symlink()):
        raise ValueError("existing product units require reconciliation")
    for path in (Path("/opt"), Path("/var/lib")):
        if shutil.disk_usage(path).free < MIN_DISK:
            raise ValueError("insufficient disk space")
    cluster_ports = set()
    if mode == "dedicated" and shutil.which("pg_lsclusters"):
        for row in read_command(["pg_lsclusters", "--no-header"]).splitlines():
            columns = row.split()
            if len(columns) < 3 or not columns[2].isdigit():
                raise ValueError("unrecognized PostgreSQL cluster observation")
            if columns[:2] == ["16", "drcontrol"]:
                raise ValueError("dedicated cluster already exists")
            cluster_ports.add(int(columns[2]))
    if shutil.which("nginx"):
        read_command(["systemctl", "is-active", "nginx"])
        read_command(["nginx", "-t"])
        config = read_command(["nginx", "-T"])
        if not re.search(r"(?m)^\s*include\s+/etc/nginx/conf\.d/\*\.conf\s*;", config):
            raise ValueError("existing nginx does not include the product drop-in")
    shared = check_ports(http=http, https=https, pg=pg, name=server_name,
                         reserved=reserved_ports(payload / "release"),
                         listeners=parse_listeners(read_command(["ss", "-Hltnp"])),
                         cluster_ports=cluster_ports, mode=mode)
    packages = apt_plan.plan(payload / "debs", workspace, mode=mode)
    policy = Path("/usr/sbin/policy-rc.d")
    if packages["install_actions"] and (policy.exists() or policy.is_symlink()):
        raise ValueError("existing package-service policy requires operator reconciliation")
    plan = {"mode": mode, "http_port": http, "https_port": https,
            "pg_port": pg, "api_port": API_PORT, "server_name": server_name,
            "shared_nginx_ports": shared, "packages": packages["install_actions"],
            "installation_authorized": False,
            "requires_activation_checks": ["nginx config collision test", "database and service health"]
                + (["external database read-only admission using operator-supplied URL"] if mode == "external" else [])}
    return bind_runtime_profile(plan, payload)


def bind_runtime_profile(plan, payload):
    """Include authenticated profile evidence in the read-only plan digest."""
    profile = verifier.runtime_profile(payload)
    if not profile:
        return plan
    return {**plan, **profile, "requires_activation_checks":
            [*plan["requires_activation_checks"],
             "optional MCP host lifecycle admission not qualified; inactive preparation only"]}


def package_files(bundle):
    verifier.reject_links(bundle)
    if not bundle.is_dir():
        raise ValueError("bundle directory missing")
    archives = list(bundle.glob("datarelay-control-native-*-noble-amd64.tar.gz"))
    if len(archives) != 1:
        raise ValueError("exactly one native archive required")
    archive = archives[0]
    stem = archive.name.removesuffix(".tar.gz")
    return archive, bundle / (stem + ".manifest.json"), bundle / (stem + ".manifest.json.sig")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", required=True, type=Path)
    parser.add_argument("--trusted-public-key", required=True, type=Path)
    parser.add_argument("--expected-public-key-sha256", required=True)
    parser.add_argument("--expected-publisher", required=True)
    parser.add_argument("--http-port", type=int, default=18080)
    parser.add_argument("--https-port", type=int, default=18443)
    parser.add_argument("--pg-port", type=int, default=55433)
    parser.add_argument("--database-mode", choices=("dedicated", "external"), default="dedicated",
                        help="External dry-run plans client-only packages; DB connection is not yet checked")
    parser.add_argument("--server-name", default="_")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--non-interactive", action="store_true")
    args = parser.parse_args()
    if not args.dry_run:
        parser.exit(3, "NATIVE_INSTALL=REFUSED: host effectful backend not yet qualified; use --dry-run\n")
    with tempfile.TemporaryDirectory(prefix="native-install-plan-") as temporary:
        workspace = Path(temporary)
        payload = workspace / "verified"
        try:
            archive, manifest, signature = package_files(args.bundle.absolute())
            doc = verifier.verify(archive, manifest, signature, args.trusted_public_key.absolute(),
                                  args.expected_public_key_sha256, args.expected_publisher, payload)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            parser.exit(4, "NATIVE_INSTALL=FAIL: bundle verification failed; no host changes\n")
        try:
            plan = fresh_host_plan(payload, workspace, http=args.http_port, https=args.https_port,
                                   pg=args.pg_port, server_name=args.server_name, mode=args.database_mode)
            verifier.require_profile_binding(plan, doc)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            # Never print command output or a potentially sensitive host path.
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            parser.exit(3, "NATIVE_INSTALL=FAIL: preflight: " + reason + "; no host changes\n")
        from install_host import plan_digest
        print(json.dumps({"status": "DRY_RUN", "version": doc["version"],
                          "artifact_sha256": doc["artifact_sha256"],
                          "plan_sha256": plan_digest(plan), **plan}, sort_keys=True))


if __name__ == "__main__":
    main()
