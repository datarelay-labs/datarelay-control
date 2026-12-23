"""Initial installed-host qualification on a fresh GitHub-hosted Noble VM.

This is CI test code, not a customer command or a runtime approval bypass.
The workflow allocates a new hosted VM for each scenario. No production
credentials, customer inputs, arbitrary endpoints or signing keys enter it.
"""
import argparse
from contextlib import redirect_stdout, redirect_stderr
import io
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import pwd
import stat
import subprocess
import sys
import tempfile

from qualification_artifacts import identity, verify, VERSIONS, PUBLISHER

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / "scripts/native-install/lib"


def run(args, timeout=60):
    return subprocess.check_output(args, text=True, timeout=timeout).strip()


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def load_operator():
    sys.path.insert(0, str(LIB))
    spec = importlib.util.spec_from_file_location("native_operator", LIB / "operator-cli.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def preexisting_clusters(output):
    # pg_lsclusters aligns columns to the longest cluster name. A newly
    # installed drcontrol row must not cause false differences in the
    # pre-existing cluster's whitespace.
    rows=[]
    for line in output.splitlines():
        fields=line.split()
        require(len(fields)>=7, "unexpected cluster inventory")
        if fields[:2] != ["16", "drcontrol"]:
            rows.append(fields)
    return sorted(rows)


def fixture_snapshot():
    """Read exact pre-existing cluster configuration and unrelated site bytes.

    The product-specific drcontrol cluster and its own site are excluded,
    not the other cluster or shared nginx configuration.
    """
    clusters = preexisting_clusters(run(["pg_lsclusters", "--no-header"]))
    require(any(fields[:2] == ["16", "main"] and fields[3] == "online"
                for fields in clusters), "pre-existing PostgreSQL 16/main not online")
    paths = [Path("/etc/postgresql/16/main"), Path("/etc/nginx")]
    files = {}
    for directory in paths:
        require(directory.is_dir(), "pre-existing configuration missing")
        for path in sorted(directory.rglob("*")):
            if path == Path("/etc/nginx/conf.d/datarelay-control.conf"):
                continue
            if path.is_symlink():
                files[str(path)] = {"link": os.readlink(path),
                                    "sha256": file_hash(path) if path.is_file() else None}
            elif path.is_file():
                files[str(path)] = {"sha256": file_hash(path)}
    data = run(["runuser", "-u", "postgres", "--", "psql", "--cluster", "16/main",
                "-XAt", "-v", "ON_ERROR_STOP=1", "-d", "native_qual_fixture",
                "-c", "SELECT md5(string_agg(v, ',' ORDER BY v)) FROM fixture_rows"])
    response = run(["curl", "--noproxy", "*", "-fsS", "--max-time", "10",
                    "http://127.0.0.1:18081/native-qualification"])
    require(bool(data) and response == "native-qualification-alongside",
            "independent fixture not available")
    return {"clusters": clusters, "files": files, "sample_db_sha256": hashlib.sha256(data.encode()).hexdigest(),
            "site_body_sha256": hashlib.sha256(response.encode()).hexdigest()}


def root_binding():
    # Exact tracked installer receipts and retained secrets are measured,
    # not copied or printed. This is a same-version no-op observation.
    root = Path("/opt/datarelay-control")
    state = Path("/var/lib/datarelay-control")
    etc = Path("/etc/datarelay-control")
    files = list(root.glob(".install-*.json")) + [state/"install-state.json", state/"tls/server.crt",
            state/"tls/server.key", etc/"datarelay-control.env"]
    result = {}
    for path in files:
        info = path.stat()
        result[str(path)] = [info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, file_hash(path)]
    result["current"] = os.readlink(root/"current")
    return result


def public_cli(script, args, *, expected, expected_code=0):
    """Execute the documented shell wrapper; never relay raw CLI output."""
    require(script in {"install.sh", "operator.sh"}, "unknown public wrapper")
    result = subprocess.run(["bash", str(LIB.parent / script), *args],
                            cwd=ROOT, capture_output=True, text=True, timeout=180)
    require(result.returncode == expected_code, f"{script} failed (exit {result.returncode})")
    try:
        value = json.loads(result.stdout)
    except ValueError:
        raise RuntimeError(f"{script} returned invalid evidence") from None
    require(type(value) is dict and value.get("status") == expected,
            f"{script} terminal status differs")
    return value


def operator_call(operator, base, operation, *options, effect=False, expected="SUCCESS", expected_code=0):
    """Only known statuses and phase names may reach the public CI log."""
    if not effect:
        require(operation in operator.READ_OPERATIONS, "unknown public operation")
        return public_cli("operator.sh", [operation, *base, *options],
                          expected=expected, expected_code=expected_code)
    stdout, stderr = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = operator._run([operation, *base, *options], effect_contract=True)
    except SystemExit as exc:
        raise RuntimeError(f"{operation} refused (exit {exc.code})") from None
    if code != expected_code:
        raise RuntimeError(f"{operation} failed (exit {code})")
    try:
        result = json.loads(stdout.getvalue())
    except ValueError:
        raise RuntimeError(f"{operation} returned invalid evidence") from None
    require(result.get("status") == expected, f"{operation} terminal status differs")
    return result


def hosted_install_parent(operator):
    """Prepare the disposable runner's canonical install parent only.

    Never chown, recurse, change any other directory, or weaken access.
    A non-root-owned or substituted /opt is an unsupported fixture.
    Caller has already verified the signed private artifacts, exact
    hosted run identity and absence of existing product state.
    """
    identity()
    require(os.geteuid()==0,"hosted parent preparation requires root")
    path=Path("/opt")
    require(not any(p.is_symlink() for p in (path,*path.parents)),
            "hosted install parent is linked")
    fd=os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        before=os.fstat(fd)
        mode=stat.S_IMODE(before.st_mode)
        print("NATIVE_HOST_PARENT="+json.dumps({"uid":before.st_uid,"gid":before.st_gid,
            "mode":format(mode,"04o")},sort_keys=True),flush=True)
        require(before.st_uid==0 and stat.S_ISDIR(before.st_mode)
                and (path.lstat().st_dev,path.lstat().st_ino)==(before.st_dev,before.st_ino),
                "unsupported hosted install parent identity")
        # The disposable runner may allow writes for tool installation.
        # At this point build tools are finished; remove only group/other
        # write bits, preserving owner, group and all remaining mode bits.
        desired=mode & ~0o022
        if desired!=mode:
            os.fchmod(fd,desired)
            os.fsync(fd)
        after=os.fstat(fd)
        live=path.lstat()
        require((after.st_dev,after.st_ino,after.st_uid,after.st_gid,stat.S_IMODE(after.st_mode))==
                (before.st_dev,before.st_ino,before.st_uid,before.st_gid,desired)
                and (live.st_dev,live.st_ino)==(after.st_dev,after.st_ino),
                "hosted install parent preparation differs")
    finally:
        os.close(fd)
    operator.tx.protected_dir(path)
    return {"owner_uid":before.st_uid,"original_mode":format(mode,"04o"),
            "admitted_mode":format(desired,"04o"),"write_bits_removed":desired!=mode}


def qualify(directory, out, expected_proof, expected_pin, scenario="alongside"):
    ctx = identity()
    require(os.geteuid() == 0, "hosted qualification requires root")
    git = ["git", "-c", "safe.directory="+str(ROOT), "-C", str(ROOT)]
    require(run([*git, "rev-parse", "HEAD"]) == ctx["commit"], "wrong checkout")
    require(not run([*git, "status", "--porcelain"]), "dirty checkout")
    # Guard against accidental use on an existing Control host. The
    # workflow also uses only GitHub-managed ephemeral virtual machines.
    for path in ("/opt/datarelay-control", "/opt/.datarelay-control-uninstall",
                 "/etc/datarelay-control", "/var/lib/datarelay-control",
                 "/var/lib/datarelay-control-logs", "/var/log/datarelay-control"):
        require(not os.path.lexists(path), "existing Control installation")
    try:
        pwd.getpwnam("datarelay-control")
    except KeyError:
        pass
    else:
        raise RuntimeError("existing Control account")
    row = verify(directory, ctx, expected_proof=expected_proof, expected_pin=expected_pin,
                 expected_variant="migration-failure" if scenario=="migration-failure" else "normal")
    run(["bash", str(LIB.parent/"preflight.sh")])
    operator = load_operator()
    base = ["--bundle", str(directory/VERSIONS[0]),
            "--trusted-public-key", str(directory/"test-public.pem"),
            "--expected-public-key-sha256", row["public_key_sha256"],
            "--expected-publisher", PUBLISHER]
    # Verify both exact artifacts and embedded committed identity BEFORE
    # any host effect, using the existing pre-venv verifier.
    for version in VERSIONS:
        args = operator.parser().parse_args(["status", "--bundle", str(directory/version), *base[2:]])
        with tempfile.TemporaryDirectory(prefix="native-qualification-admission-") as tmp:
            payload, doc, workspace, trust = operator.verify_bundle(args.bundle, Path(tmp)/"bundle", args)
            require(doc["artifact_sha256"] == row["bundles"][version]["artifact_sha256"],
                    "verified bundle hash differs")
            inventory=json.loads((payload/"sbom/component-inventory-validation.json").read_text())
            require(inventory["test_only"] is True and inventory["private_fixture_admitted"] is True
                    and inventory["python_lock_coverage"] is True and inventory["release_eligible"] is False,
                    "private fixture inventory admission differs")
            build = json.loads((payload/"BUILD_IDENTITY.json").read_text())
            require(build.get("git_sha") == ctx["commit"] and build.get("git_dirty") is False,
                    "embedded commit identity differs")
            from fault_bundle import FILE, REVISION
            fault=payload/"release/alembic/versions"/FILE
            require(fault.is_file()==(scenario=="migration-failure" and version==VERSIONS[1]),
                    "qualification migration variant differs")
    out.mkdir(mode=0o755, exist_ok=False)
    steps = {}
    def record(name, **evidence):
        steps[name] = {"status": "PASS", **evidence}
        (out/"result.json").write_text(json.dumps({**ctx, "scope": scenario,
            "artifact_sha256": row["bundles"][VERSIONS[0]]["artifact_sha256"],
            "steps": steps, "complete_lifecycle_qualified": False}, sort_keys=True, indent=2)+"\n")
    record("hosted-install-parent",**hosted_install_parent(operator))
    if scenario in ("fresh","external-db"):
        from qualify_modes import qualify_mode
        return qualify_mode(operator,base,scenario,record)
    if scenario=="offline":
        from qualify_offline import qualify_offline
        return qualify_offline(operator,base,directory,record)
    if scenario in ("pre-migration-failure","migration-failure"):
        from qualify_failure import qualify_failure
        return qualify_failure(operator,base,directory,scenario,record)
    if scenario=="functional-attach":
        from qualify_modes import plan_install,install_and_admit
        before=fixture_snapshot()
        _,sha=plan_install(operator,base,"dedicated")
        install_and_admit(operator,base,sha,"dedicated")
        result=subprocess.run(["bash",str(ROOT/"e2e/native-runtime/run-native-runtime-e2e.sh"),
            "--attach-url","https://localhost:18443","--attach-env","/etc/datarelay-control/datarelay-control.env",
            "--evidence",str(out/"functional")],capture_output=True,text=True,timeout=480)
        require(result.returncode==0,"installed functional attach failed")
        report=json.loads((out/"functional/attach-result.json").read_text())
        require(all(report[k]==v for k,v in ctx.items()) and report["mode"]=="installed-https"
                and report["failed"]==0 and report["routes"]==5 and report["same_service_processes"]
                and report["checks"]>0 and fixture_snapshot()==before,"installed functional evidence differs")
        record("native-runtime-functional-attach",checks=report["checks"],routes=5,same_service_processes=True)
        # Independent real-systemd evidence on this exact disposable signed
        # base fixture, not optional MCP activation or production service.
        from install_service import NativeServices
        from install_nginx import verify_https
        root = Path("/opt/datarelay-control")
        with operator.tx.exclusive(root):
            committed = operator.host._committed_install_record_locked(root, operator.host.STATE)
            require(committed["artifact_sha256"] == row["bundles"][VERSIONS[0]]["artifact_sha256"]
                    and committed["version"] == VERSIONS[0] and committed["mode"] == "dedicated",
                    "API restart fixture identity differs")
            receipt_before = root_binding()
            adapter = NativeServices(root/"releases"/VERSIONS[0], dedicated=True)
            scheduler = adapter.profile_runtime_snapshot(api_active=True)
            require(adapter.profile_stop_api(scheduler), "API-only stop failed")
            require(adapter.profile_start_api(scheduler), "API-only start failed")
            require(adapter.verify_profile_runtime_continuity(scheduler, api_active=True) == scheduler
                    and verify_https(port=18443, server_name="_", cert=root/".install-tls.crt", password=None)
                    and root_binding() == receipt_before and fixture_snapshot() == before,
                    "API-only restart changed owned or alongside resources")
        record("native-base-api-only-restart", scheduler_identity_preserved=True,
               https_verified=True, ownership_preserved=True, optional_mcp_activated=False)
        return
    if scenario=="native-soak":
        from qualify_modes import plan_install,install_and_admit
        before=fixture_snapshot()
        _,sha=plan_install(operator,base,"dedicated")
        install_and_admit(operator,base,sha,"dedicated")
        py=Path("/opt/datarelay-control/current/venv/bin/python")
        with (out/"native-soak-private.log").open("xb") as log:
            (out/"native-soak-private.log").chmod(0o600)
            result=subprocess.run([str(py),"-B",str(ROOT/"e2e/native-install/qualify_native_soak.py"),
                "--evidence",str(out/"native-soak")],stdout=log,stderr=subprocess.STDOUT,timeout=2700)
        require(result.returncode==0,"installed native soak failed")
        report=json.loads((out/"native-soak/result.json").read_text())
        require(all(report[k]==v for k,v in ctx.items()) and report["status"]=="PASS"
                and report["scope"]=="installed-native-soak" and report["same_services"]
                and report["checkpoint_verified"] and fixture_snapshot()==before,"native soak evidence differs")
        record("native-runtime-soak",**{k:v for k,v in report.items() if k not in (*ctx,"status","scope")})
        return
    if scenario=="network-apply":
        from qualify_modes import plan_install,install_and_admit
        from qualify_network_apply import qualify_network_apply
        import install_nginx
        before=fixture_snapshot()
        _,sha=plan_install(operator,base,"dedicated")
        install_and_admit(operator,base,sha,"dedicated")
        qualify_network_apply(install_nginx,record)
        require(fixture_snapshot()==before,"network apply changed independent fixture")
        return
    if scenario=="browser-preflight":
        from qualify_modes import plan_install,install_and_admit
        before=fixture_snapshot()
        _,sha=plan_install(operator,base,"dedicated")
        install_and_admit(operator,base,sha,"dedicated")
        require(fixture_snapshot()==before,"browser preflight changed independent fixture")
        cert=Path("/opt/datarelay-control/.install-tls.crt")
        # Only the public certificate is made readable to the separate
        # non-root browser step; no credentials or private keys.
        (out/"browser-public-ca.crt").write_bytes(cert.read_bytes())
        record("browser-host-admission",https_verified=True,
            public_ca_sha256=file_hash(cert),user_acceptance_qualified=False)
        return
    require(scenario=="alongside","unknown qualification scenario")
    before = fixture_snapshot()
    record("alongside-baseline", fingerprint=hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest())
    # Exercise the documented read-only executable rather than substituting
    # its Python planning helper. The internal effect still independently
    # reconstructs the plan and requires the exact digest before installation.
    preview = public_cli("install.sh", [*base, "--dry-run"], expected="DRY_RUN")
    plan_sha = preview["plan_sha256"]
    require(preview["version"] == VERSIONS[0]
            and preview["artifact_sha256"] == row["bundles"][VERSIONS[0]]["artifact_sha256"]
            and preview["mode"] == "dedicated" and operator.tx.DIGEST.fullmatch(plan_sha),
            "public dry-run identity differs")
    require(fixture_snapshot() == before, "preflight changed independent fixture")
    record("signed-dry-run", plan_sha256=plan_sha)
    # Internal parser/dispatcher only; the public executable remains
    # read-only until full host qualification and release authorization.
    operator_call(operator,base,"install","--confirm","INSTALL",
                  "--expected-plan-sha256",plan_sha,effect=True)
    require(fixture_snapshot() == before, "installation changed independent fixture")
    record("alongside-install", unchanged_independent_fixture=True)
    binding = root_binding()
    for _ in range(2):
        operator_call(operator,base,"status",expected="ALREADY_INSTALLED")
        require(root_binding() == binding, "same-version admission changed receipts or secrets")
    history = operator_call(operator,base,"history",expected="HISTORY")
    require(history["receipt_count"] == 0 and history["latest_status"] is None
            and [v["version"] for v in history["versions"]] == [VERSIONS[0]]
            and root_binding() == binding, "initial public history differs")
    record("same-version-readonly-admission", unchanged_receipts=True,
           public_cli=True, initial_history_verified=True)
    # Real HTTPS and database restriction checks, not mocked callbacks.
    require(operator.host.nginx.verify_https(port=18443, server_name="_",
            cert=Path("/opt/datarelay-control/.install-tls.crt"), password=None), "HTTPS health failed")
    db = operator.host.database.dedicated_restore_identity(socket_dir=Path("/run/postgresql"),
         data_directory=Path("/var/lib/postgresql/16/drcontrol"), port=55433, administrator="postgres")
    require(db["restricted"] and db["login"], "dedicated application role not restricted")
    record("https-and-restricted-role")
    from qualify_transitions import qualify_transitions
    qualify_transitions(operator, base, directory, before, record)
    from qualify_removal import qualify_removal
    qualify_removal(operator, base, before, record)
    # Offline, fresh, external, failure injection, functional and
    # performance remain separate gates.


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bundles", type=Path, required=True)
    p.add_argument("--evidence", type=Path, required=True)
    p.add_argument("--expected-proof", required=True)
    p.add_argument("--expected-pin", required=True)
    p.add_argument("--scenario", choices=("alongside","fresh","external-db","offline","pre-migration-failure","migration-failure","functional-attach","network-apply","browser-preflight","native-soak"), default="alongside")
    args = p.parse_args()
    identity()
    operator = load_operator()
    sink = sys.stderr  # survive operator_call's private stdout/stderr capture
    def emit(row):
        print("NATIVE_QUALIFICATION_FAILURE="+json.dumps(row, sort_keys=True), file=sink, flush=True)
    with operator.tx.observe_failures(emit):
        qualify(args.bundles.absolute(), args.evidence.absolute(), args.expected_proof, args.expected_pin,args.scenario)


if __name__ == "__main__":
    main()
