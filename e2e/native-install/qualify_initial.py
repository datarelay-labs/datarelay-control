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


def operator_call(operator, base, operation, *options, effect=False, expected="SUCCESS", expected_code=0):
    """Only known statuses and phase names may reach the public CI log."""
    stdout, stderr = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = (operator._run([operation, *base, *options], effect_contract=True)
                    if effect else operator.main([operation, *base, *options]))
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


def qualify(directory, out, expected_proof, expected_pin, scenario="alongside"):
    ctx = identity()
    require(os.geteuid() == 0, "hosted qualification requires root")
    git = ["git", "-c", "safe.directory="+str(ROOT), "-C", str(ROOT)]
    require(run([*git, "rev-parse", "HEAD"]) == ctx["commit"], "wrong checkout")
    require(not run([*git, "status", "--porcelain"]), "dirty checkout")
    # Guard against accidental use on an existing Control host. The
    # workflow also uses only GitHub-managed ephemeral virtual machines.
    for path in ("/opt/datarelay-control", "/opt/.datarelay-control-uninstall",
                 "/etc/datarelay-control", "/var/lib/datarelay-control"):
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
    with tempfile.TemporaryDirectory(prefix="native-qualification-plan-") as tmp:
        args = operator.parser().parse_args(["status", *base])
        payload, doc, workspace, trust = operator.verify_bundle(args.bundle, Path(tmp)/"bundle", args)
        plan = operator.install_plan.fresh_host_plan(payload, workspace, http=18080, https=18443,
                                                     pg=55433, server_name="_", mode="dedicated")
        plan_sha = operator.host.plan_digest(plan)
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
    record("same-version-readonly-admission", unchanged_receipts=True)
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
    p.add_argument("--scenario", choices=("alongside","fresh","external-db","offline","pre-migration-failure","migration-failure","functional-attach","browser-preflight","native-soak"), default="alongside")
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
