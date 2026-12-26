"""Native installer durable transaction contract; private filesystem only."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/native-install/lib"))
import install_transaction as tx

IDENTITY = dict(version="1.0.0", digest="a" * 64, mode="dedicated", plan_digest="b" * 64)


def fixture_steps(root, *, fail=None, interrupted=None, compensation_fail=None):
    events = []
    def make(name):
        resource = root / ("owned-" + name)
        def apply():
            state = tx.read_json(root / ".install-transaction.json")
            assert state["phases"][-1] == {"name": name, "status": "APPLYING"}
            assert not resource.exists()
            resource.write_text(name)
            events.append(("apply", name))
            if name == interrupted:
                raise KeyboardInterrupt()
            if name == fail:
                raise RuntimeError("injected partial effect")
            return resource.read_text() == name
        def compensate():
            state = tx.read_json(root / ".install-transaction.json")
            assert state["status"] == "ROLLING_BACK"
            events.append(("undo", name))
            if name == compensation_fail:
                return False
            if resource.exists():
                assert resource.read_text() == name
                resource.unlink()
            return not resource.exists()
        return tx.Step(name, apply, compensate)
    return [make(name) for name in tx.PHASES], events


def test_success_records_all_phases_and_refuses_implicit_replay(tmp_path):
    steps, events = fixture_steps(tmp_path)
    assert tx.execute(tmp_path, **IDENTITY, steps=steps) == 0
    state = tx.read_json(tmp_path / ".install-transaction.json")
    assert state["status"] == "COMMITTED"
    assert state["phases"] == [{"name": name, "status": "APPLIED"} for name in tx.PHASES]
    assert events == [("apply", name) for name in tx.PHASES]
    with pytest.raises(tx.RecoveryRequired):
        tx.execute(tmp_path, **IDENTITY, steps=steps)
    with pytest.raises(tx.RecoveryRequired):
        tx.recover(tmp_path, **IDENTITY, steps=steps)


@pytest.mark.parametrize("phase", tx.PHASES)
def test_partial_effect_failure_compensates_every_begun_phase(tmp_path, phase):
    unrelated = tmp_path / "operator-data"
    unrelated.write_text("preserve")
    steps, events = fixture_steps(tmp_path, fail=phase)
    assert tx.execute(tmp_path, **IDENTITY, steps=steps) == 5
    begun = tx.PHASES[:tx.PHASES.index(phase)+1]
    assert events == [("apply", n) for n in begun] + [("undo", n) for n in reversed(begun)]
    state = tx.read_json(tmp_path / ".install-transaction.json")
    assert state["status"] == "ROLLED_BACK"
    assert all(row["status"] == "RESTORED" for row in state["phases"])
    assert not list(tmp_path.glob("owned-*"))
    assert unrelated.read_text() == "preserve"


def test_compensation_failure_stops_and_preserves_dependency_evidence(tmp_path):
    steps, events = fixture_steps(tmp_path, fail="activation", compensation_fail="activation")
    assert tx.execute(tmp_path, **IDENTITY, steps=steps) == 6
    state = tx.read_json(tmp_path / ".install-transaction.json")
    assert state["status"] == "RECOVERY_REQUIRED"
    assert events[-1] == ("undo", "activation")
    assert (tmp_path / "owned-release").is_file()
    with pytest.raises(tx.RecoveryRequired):
        tx.execute(tmp_path, **IDENTITY, steps=steps)
    steps, _ = fixture_steps(tmp_path)
    assert tx.recover(tmp_path, **IDENTITY, steps=steps) == 5
    assert not list(tmp_path.glob("owned-*"))


def test_interrupted_apply_is_not_replayed_and_requires_exact_identity(tmp_path):
    steps, events = fixture_steps(tmp_path, interrupted="database")
    with pytest.raises(KeyboardInterrupt):
        tx.execute(tmp_path, **IDENTITY, steps=steps)
    state = tx.read_json(tmp_path / ".install-transaction.json")
    assert state["status"] == "INSTALLING"
    assert state["phases"][-1] == {"name": "database", "status": "APPLYING"}
    with pytest.raises(tx.RecoveryRequired):
        tx.execute(tmp_path, **IDENTITY, steps=steps)
    with pytest.raises(tx.RecoveryRequired):
        tx.recover(tmp_path, **{**IDENTITY, "version": "1.0.1"}, steps=steps)
    with pytest.raises(tx.RecoveryRequired):
        tx.recover(tmp_path, **{**IDENTITY, "plan_digest": "c" * 64}, steps=steps)
    assert tx.recover(tmp_path, **IDENTITY, steps=steps) == 5
    assert not list(tmp_path.glob("owned-*"))


def test_exclusive_lock_and_symlink_journal_refusal(tmp_path):
    steps, _ = fixture_steps(tmp_path)
    with tx.exclusive(tmp_path):
        with pytest.raises(tx.RecoveryRequired, match="active"):
            tx.execute(tmp_path, **IDENTITY, steps=steps)
    external = tmp_path / "external"
    external.write_text("preserve")
    (tmp_path / ".install-transaction.json").symlink_to(external)
    with pytest.raises(tx.RecoveryRequired):
        tx.execute(tmp_path, **IDENTITY, steps=steps)
    assert external.read_text() == "preserve"


def test_current_switch_only_exact_release_and_reverse(tmp_path):
    releases = tmp_path / "releases"
    releases.mkdir()
    for version in ("1.0.0", "1.0.1"):
        (releases / version).mkdir()
        (releases / version / "marker").write_text(version)
    with tx.exclusive(tmp_path):
        assert tx.switch_current(tmp_path, expected=None, target="releases/1.0.0")
        assert (tmp_path / "current/marker").read_text() == "1.0.0"
        with pytest.raises(tx.RecoveryRequired):
            tx.switch_current(tmp_path, expected=None, target="releases/1.0.1")
        assert tx.switch_current(tmp_path, expected="releases/1.0.0", target="releases/1.0.1")
        assert tx.switch_current(tmp_path, expected="releases/1.0.1", target="releases/1.0.0")
        assert tx.switch_current(tmp_path, expected="releases/1.0.0", target=None)
    assert not (tmp_path / "current").exists()
    assert (releases / "1.0.0/marker").read_text() == "1.0.0"
    assert (releases / "1.0.1/marker").read_text() == "1.0.1"


def test_current_refuses_nonproduct_target(tmp_path):
    current = tmp_path / "current"
    current.symlink_to("/etc")
    with tx.exclusive(tmp_path):
        with pytest.raises(tx.RecoveryRequired):
            tx.switch_current(tmp_path, expected=None, target=None)
    assert current.readlink() == Path("/etc")



def load_plan():
    import importlib.util
    path = ROOT / "scripts/native-install/lib/install-plan.py"
    spec = importlib.util.spec_from_file_location("install_plan", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_port_admission_reuses_signed_product_contract_and_checks_all_owners():
    module = load_plan()
    reserved = module.reserved_ports(ROOT)
    assert {5432, 55432, 8000, 8080, 8099, 5514} <= reserved
    listeners = module.parse_listeners(
        'LISTEN 0 511 127.0.0.1:18080 0.0.0.0:* users:(("nginx",pid=12,fd=7))\n'
        'LISTEN 0 511 [::]:18443 [::]:* users:(("nginx",pid=12,fd=8))\n'
        'LISTEN 0 511 127.0.0.1:55100 0.0.0.0:* users:(("other",pid=19,fd=7))\n'
        'LISTEN 0 511 127.0.0.1:55101 0.0.0.0:*\n')
    args = dict(http=18080, https=18443, pg=55433, name="control.example.invalid",
                reserved=reserved, listeners=listeners, cluster_ports=set())
    assert module.check_ports(**args) == [18080, 18443]
    for changed in ({"name": "_"}, {"http": 8000}, {"http": 55100}, {"http": 55101},
                    {"https": 18080}, {"pg": 18000}, {"cluster_ports": {55433}},
                    {"name": "bad;directive"}, {"listeners": {18000: [{"nginx"}]}},
                    {"listeners": {18080: [{"nginx", "other"}]}}):
        with pytest.raises(ValueError):
            module.check_ports(**{**args, **changed})


def test_install_public_cli_help_unknown_and_fail_closed(tmp_path):
    import subprocess
    script = ROOT / "scripts/native-install/install.sh"
    args = ["bash", str(script)]
    assert subprocess.run(args+["--help"], capture_output=True).returncode == 0
    assert subprocess.run(args+["--unknown"], capture_output=True).returncode == 2
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    key = tmp_path / "outside.pem"
    key.write_text("not a key")
    opts = ["--bundle", str(bundle), "--trusted-public-key", str(key),
            "--expected-public-key-sha256", "a"*64, "--expected-publisher", "fixture"]
    before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    result = subprocess.run(args+opts, capture_output=True, text=True)
    assert result.returncode == 3 and "REFUSED" in result.stderr
    result = subprocess.run(args+opts+["--dry-run"], capture_output=True, text=True)
    assert result.returncode == 4 and "no host changes" in result.stderr
    assert before == sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))


def test_install_plan_admits_only_exact_bundle_names(tmp_path):
    module = load_plan()
    archive = tmp_path / "datarelay-control-native-1.0.0-noble-amd64.tar.gz"
    archive.touch()
    assert module.package_files(tmp_path) == (
        archive, tmp_path / "datarelay-control-native-1.0.0-noble-amd64.manifest.json",
        tmp_path / "datarelay-control-native-1.0.0-noble-amd64.manifest.json.sig")
    (tmp_path / "datarelay-control-native-2.0.0-noble-amd64.tar.gz").touch()
    with pytest.raises(ValueError):
        module.package_files(tmp_path)



def test_native_configuration_uses_canonical_secrets_and_never_replaces(tmp_path):
    import install_database as db
    import stat
    from urllib.parse import urlsplit
    directory = tmp_path / "config"
    directory.mkdir(mode=0o700)
    path = db.create_config(ROOT, directory, http=49177, https=49178, pg_port=49179)
    original = path.read_bytes()
    values = db.read_config(ROOT, path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert values["APP_ENV"] == "production"
    assert values["REQUIRE_AUTH"] == "true"
    assert values["GDC_DEPLOYMENT_MODE"] == "native"
    assert values["GDC_HTTP_PORT"] == "49177"
    assert values["GDC_HTTPS_PORT"] == "49178"
    url = urlsplit(values["DATABASE_URL"])
    assert (url.username, url.hostname, url.port, url.path) == (
        "datarelay_control", "127.0.0.1", 49179, "/datarelay_control")
    assert len(url.password) >= 32
    secrets = [values[key] for key in (
        "SECRET_KEY", "JWT_SECRET_KEY", "ENCRYPTION_KEY", "GDC_PROTECTION_HASH_SALT")]
    assert len(set(secrets)) == len(secrets) and all(len(value) >= 32 for value in secrets)
    with pytest.raises(FileExistsError):
        db.create_config(ROOT, directory, http=49177, https=49178, pg_port=49179)
    assert path.read_bytes() == original
    assert list(directory.iterdir()) == [path]


@pytest.mark.parametrize("url", [
    "sqlite:///local.db", "postgresql://user@host/db",
    "postgresql://user:pw@host/db\nAPP_ENV=development",
    "postgresql://user:pw@host:99999/db",
    "postgresql://user:pw@host/",
])
def test_config_rejects_invalid_external_url_without_files(tmp_path, url):
    import install_database as db
    with pytest.raises(ValueError):
        db.create_config(ROOT, tmp_path, http=49177, https=49178, pg_port=49179,
                         database_url=url)
    assert not list(tmp_path.iterdir())


def test_external_url_preserved_without_provisioning(tmp_path):
    import install_database as db
    url = "postgresql://app:fixture-only-strong-password-abcdef@db.example.invalid:5432/owned?sslmode=verify-full"
    path = db.create_config(ROOT, tmp_path, http=49177, https=49178, pg_port=49179,
                            database_url=url)
    assert db.read_config(ROOT, path)["DATABASE_URL"] == url


def test_migration_checks_use_exact_pre_upgrade_contract(monkeypatch, tmp_path):
    import install_database as db
    import subprocess
    calls = []
    def command(release, config, args, **kwargs):
        calls.append(args)
        fresh = "--pre-upgrade" in args
        code = 2 if fresh else 0
        return subprocess.CompletedProcess(args, code, json.dumps({
            "exit_code": code, "repo_heads": ["revision"], "db_revision_is_head": not fresh,
            "ok": True, "errors": [], "db_revision": None if fresh else "revision"}), "")
    monkeypatch.setattr(db, "app_command", command)
    monkeypatch.setattr(db, "admit_database", lambda *args: {"ok": True})
    result = db.migrate_fresh(tmp_path, tmp_path/"env", run_migrate_unit=lambda: True)
    assert result["db_revision_is_head"] is True
    assert calls == [
        ["-m", "app.db.validate_migrations", "--json", "--pre-upgrade"],
        ["-m", "app.db.validate_migrations", "--json"],
    ]
    with pytest.raises(RuntimeError, match="explicit migration unit failed"):
        db.migrate_fresh(tmp_path, tmp_path/"env", run_migrate_unit=lambda: False)


def test_native_config_refuses_symlinks_and_unprotected_file(tmp_path):
    import install_database as db
    outside = tmp_path / "outside"
    outside.write_text("preserve")
    target = tmp_path / db.ENV_NAME
    target.symlink_to(outside)
    with pytest.raises(FileExistsError):
        db.create_config(ROOT, tmp_path, http=49177, https=49178, pg_port=49179)
    with pytest.raises(OSError):
        db.read_config(ROOT, target)
    assert outside.read_text() == "preserve"
    target.unlink()
    target.write_text("DATABASE_URL=postgresql://user:pw@host/db")
    target.chmod(0o644)
    with pytest.raises(ValueError, match="unprotected"):
        db.read_config(ROOT, target)



def test_native_units_stage_and_compensate_only_owned_files(tmp_path):
    import install_service as svc
    systemd = tmp_path / "systemd"
    tmpfiles = tmp_path / "tmpfiles"
    journal = tmp_path / "journal"
    for path in (systemd, tmpfiles, journal):
        path.mkdir()
    unrelated = systemd / "unrelated.service"
    unrelated.write_text("operator configuration")
    assert svc.stage_files(ROOT, journal, dedicated=True, systemd=systemd, tmpfiles=tmpfiles)
    expected = svc.expected_files(ROOT, dedicated=True)
    bases = {"unit": systemd, "tmpfiles": tmpfiles}
    assert len(expected) == 10
    for (kind, name), data in expected.items():
        assert (bases[kind] / name).read_bytes() == data
    assert (systemd / "datarelay-control-nginx-apply.service").exists()
    assert (systemd / "datarelay-control-nginx-apply.path").exists()
    assert svc.remove_files(ROOT, journal, dedicated=True, systemd=systemd, tmpfiles=tmpfiles)
    assert list(systemd.iterdir()) == [unrelated]
    assert not list(tmpfiles.iterdir())
    assert unrelated.read_text() == "operator configuration"
    assert svc.remove_files(ROOT, journal, dedicated=True, systemd=systemd, tmpfiles=tmpfiles)


def test_native_unit_stage_rejects_existing_and_preserves_changed_files(tmp_path):
    import install_service as svc
    systemd = tmp_path / "systemd"
    tmpfiles = tmp_path / "tmpfiles"
    journal = tmp_path / "journal"
    for path in (systemd, tmpfiles, journal):
        path.mkdir()
    existing = systemd / svc.API
    existing.write_text("operator unit")
    with pytest.raises(FileExistsError):
        svc.stage_files(ROOT, journal, dedicated=False, systemd=systemd, tmpfiles=tmpfiles)
    assert existing.read_text() == "operator unit"
    assert not list(journal.iterdir())
    existing.unlink()
    assert svc.stage_files(ROOT, journal, dedicated=False, systemd=systemd, tmpfiles=tmpfiles)
    assert not list(systemd.glob("*.d"))
    # Even identical bytes at another inode are not transaction-owned.
    body = existing.read_bytes()
    other = systemd / "replacement"
    other.write_bytes(body)
    other.chmod(0o644)
    other.replace(existing)
    with pytest.raises(tx.RecoveryRequired, match="not owned"):
        svc.remove_files(ROOT, journal, dedicated=False, systemd=systemd, tmpfiles=tmpfiles)
    assert existing.read_bytes() == body


def test_partial_unit_publication_uses_durable_inode_receipt(tmp_path, monkeypatch):
    import install_service as svc
    systemd = tmp_path / "systemd"
    tmpfiles = tmp_path / "tmpfiles"
    journal = tmp_path / "journal"
    for path in (systemd, tmpfiles, journal):
        path.mkdir()
    original = svc.publish
    def fault(dest, data, receipt, receipt_path, row):
        original(dest, data, receipt, receipt_path, row)
        if row["name"] == svc.SCHEDULER:
            raise RuntimeError("injected unit write failure")
    monkeypatch.setattr(svc, "publish", fault)
    with pytest.raises(RuntimeError, match="injected"):
        svc.stage_files(ROOT, journal, dedicated=True, systemd=systemd, tmpfiles=tmpfiles)
    assert len(list(systemd.iterdir())) == 2
    assert svc.remove_files(ROOT, journal, dedicated=True, systemd=systemd, tmpfiles=tmpfiles)
    assert not list(systemd.iterdir())


def test_systemd_commands_bind_migration_and_runtime_postconditions():
    import install_service as svc
    import subprocess
    events = []
    active = {name: "inactive" for name in svc.UNITS}
    enabled = False
    def run(*args, timeout=30):
        nonlocal enabled
        events.append(args)
        action = args[1]
        stdout = ""
        if action == "show":
            name = args[-1]
            stdout = ("LoadState=loaded\nActiveState=" + active[name] +
                      "\nSubState=dead\nResult=success\nUnitFileState=" +
                      ("enabled" if name == svc.TARGET and enabled else "static") + "\n")
        elif action == "enable":
            enabled = True
        elif action == "disable":
            enabled = False
        elif action == "start" and args[-1] == svc.TARGET:
            for name in (svc.TARGET, svc.API, svc.SCHEDULER):
                active[name] = "active"
        elif action == "stop":
            for name in svc.UNITS:
                active[name] = "inactive"
        return subprocess.CompletedProcess(args, 0, stdout, "")
    host = svc.NativeServices(Path("/opt/datarelay-control/releases/1.0.0"), dedicated=True, run=run)
    assert host.start_migrate_unit()
    assert host.activate()
    with pytest.raises(tx.RecoveryRequired, match="active before migration"):
        host.start_migrate_unit()
    assert host.deactivate()
    assert ("/usr/bin/systemctl", "start", svc.MIGRATE) in events
    assert ("/usr/bin/systemctl", "stop", svc.TARGET, svc.API, svc.SCHEDULER, svc.MIGRATE) in events
    assert events.index(("/usr/bin/systemctl", "start", svc.MIGRATE)) < events.index(
        ("/usr/bin/systemctl", "start", svc.TARGET))
    assert tx.PHASES.index("units") < tx.PHASES.index("migration") < tx.PHASES.index("activation")



def test_initial_nginx_refuses_conflict_even_when_nginx_exits_zero(tmp_path):
    import install_nginx as proxy
    import subprocess
    sites, journal = tmp_path / "sites", tmp_path / "journal"
    sites.mkdir()
    journal.mkdir()
    other = sites / "other.conf"
    other.write_text("existing site")
    checks = []
    reloads = []
    def check():
        present = (sites / proxy.SITE).exists()
        checks.append(present)
        return subprocess.CompletedProcess([], 0, "", "conflicting server name" if present else "")
    def reload():
        reloads.append(True)
        return True
    assert not proxy.apply_initial(sites, journal, "candidate site", test=check, reload=reload)
    assert checks == [True, False] and len(reloads) == 1
    assert not (sites / proxy.SITE).exists()
    assert other.read_text() == "existing site"


def test_initial_nginx_preserves_replaced_site(tmp_path):
    import install_nginx as proxy
    sites, journal = tmp_path / "sites", tmp_path / "journal"
    sites.mkdir()
    journal.mkdir()
    site = proxy.publish_site(sites, journal, "candidate site")
    replacement = sites / "operator.conf"
    replacement.write_text("candidate site")
    replacement.chmod(0o644)
    replacement.replace(site)
    with pytest.raises(tx.RecoveryRequired, match="ownership"):
        proxy.remove_site(sites, journal)
    assert site.read_text() == "candidate site"


def test_initial_nginx_real_tls_and_health_login(tmp_path):
    import install_nginx as proxy
    import http.server
    import shutil
    import socket
    import subprocess
    import threading
    import time
    executable = shutil.which("nginx")
    if executable is None:
        pytest.skip("nginx not available")
    requests = []
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(("GET", self.path))
            assert self.path in ("/health/live", "/health/ready")
            data = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def do_POST(self):
            requests.append(("POST", self.path))
            assert self.path == "/api/v1/auth/login"
            assert json.loads(self.rfile.read(int(self.headers["Content-Length"]))) == {
                "username": "admin", "password": "fixture-only"}
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
        def log_message(self, *args):
            pass
    upstream = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    def free_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]
    http, https, pg = free_port(), free_port(), free_port()
    assert len({http, https, pg, upstream.server_port}) == 4
    sites, journal, tls = [tmp_path / x for x in ("sites", "journal", "tls")]
    for path in (sites, journal, tls):
        path.mkdir(mode=0o700)
    cert, key = proxy.generate_material(tls, server_name="control.example.invalid", addresses=[])
    assert key.stat().st_mode & 0o777 == 0o600
    body = proxy.render_site(http=http, https=https, api=upstream.server_port, pg=pg,
                             server_name="control.example.invalid", cert=cert, key=key, ipv6=False)
    conf = tmp_path / "nginx.conf"
    conf.write_text(
        "error_log stderr;\n"
        f"pid {tmp_path}/nginx.pid;\n"
        "events { worker_connections 32; }\nhttp { access_log off;\n"
        + "".join(f"{name}_temp_path {tmp_path}/{name};\n" for name in
                  ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"))
        + f"server {{ listen {http}; server_name unrelated.example.invalid; return 204; }}\n"
        + f"include {sites}/*.conf;\n}}\n")
    args = [executable, "-p", str(tmp_path)+"/", "-c", str(conf)]
    process = None
    def check():
        return subprocess.run([*args, "-t"], capture_output=True, text=True, timeout=10)
    def activate():
        nonlocal process
        process = subprocess.Popen([*args, "-g", "daemon off;"], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        return True
    try:
        assert proxy.apply_initial(sites, journal, body, test=check, reload=activate)
        for _ in range(50):
            try:
                if proxy.verify_https(port=https, server_name="control.example.invalid",
                                      cert=cert, password="fixture-only"):
                    break
            except (OSError, ConnectionError):
                time.sleep(0.05)
        else:
            pytest.fail("private nginx TLS health/login did not pass")
        assert process.poll() is None
        requests.clear()
        assert proxy.verify_https(port=https, server_name="control.example.invalid",
                                  cert=cert, password=None)
        assert requests == [("GET", "/health/live"), ("GET", "/health/ready")]
    finally:
        if process is not None:
            process.terminate()
            process.wait(timeout=10)
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=5)
    assert proxy.remove_site(sites, journal)
    assert proxy.config_valid(check())



def test_package_policy_guards_restore_only_owned_files(tmp_path, monkeypatch):
    import install_packages as packages
    policy = tmp_path / "policy-rc.d"
    no_main = tmp_path / "postgresql-common/createcluster.d/00-datarelay-control-no-main.conf"
    status = tmp_path / "dpkg-status"
    status.write_text("fixture")
    monkeypatch.setattr(packages, "POLICY", policy)
    monkeypatch.setattr(packages, "NO_MAIN", no_main)
    monkeypatch.setattr(packages, "DPKG_STATUS", status)
    marks = tmp_path / "extended_states"
    marks.write_text("Package: fixture\nAuto-Installed: 1\n")
    monkeypatch.setattr(packages, "EXTENDED_STATES", marks)
    receipt = {"schema_version": 2, "guards": [], "directories": [],
               "before_package_state": packages.package_state(), "effect_started": False}
    path = tmp_path / ".install-packages.json"
    tx.atomic_json(path, receipt)
    packages.guard_directories(receipt, path)
    packages.guard_file(policy, b"fixture policy", 0o755, receipt, path)
    packages.guard_file(no_main, b"fixture cluster policy", 0o644, receipt, path)
    assert packages.compensate_packages(tmp_path)
    assert not policy.exists()
    assert not no_main.parent.parent.exists()
    # Even unchanged dpkg status cannot prove that maintainer scripts had no
    # effects after an interrupted installation attempt.
    receipt["effect_started"] = True
    tx.atomic_json(path, receipt)
    assert not packages.compensate_packages(tmp_path)


def test_package_guard_existing_operator_policy_preserved(tmp_path, monkeypatch):
    import install_packages as packages
    policy = tmp_path / "policy-rc.d"
    monkeypatch.setattr(packages, "POLICY", policy)
    policy.write_text("operator policy")
    receipt = {"guards": [], "directories": [], "effect_started": False}
    with pytest.raises(tx.RecoveryRequired):
        packages.guard_file(policy, b"installer guard", 0o755, receipt, tmp_path/"receipt")
    assert policy.read_text() == "operator policy"
    assert receipt["guards"] == []



def test_host_resource_writer_pins_destination_and_never_replaces(tmp_path):
    import install_host as host
    import os
    path = tmp_path / "managed"
    info = host.create_directory(path, os.geteuid(), os.getegid(), 0o750)
    assert host.same_identity(path, info)
    record = host.exclusive_file(path, "state.json", b"initial", uid=os.geteuid(),
                                gid=os.getegid(), mode=0o600, directory_identity=info)
    assert host.same_identity(path/"state.json", record)
    with pytest.raises(FileExistsError):
        host.exclusive_file(path, "state.json", b"replacement", uid=os.geteuid(),
                            gid=os.getegid(), mode=0o600, directory_identity=info)
    assert (path/"state.json").read_bytes() == b"initial"
    path.rename(tmp_path/"original")
    path.mkdir(mode=0o750)
    with pytest.raises(tx.RecoveryRequired, match="directory changed"):
        host.exclusive_file(path, "state.json", b"unexpected", uid=os.geteuid(),
                            gid=os.getegid(), mode=0o600, directory_identity=info)
    assert not (path/"state.json").exists()


def test_new_postgres_cluster_config_writer_preserves_unrelated_files(tmp_path):
    import install_host as host
    source = ROOT/"packaging/native/postgres"
    (tmp_path/"conf.d").mkdir()
    (tmp_path/"postgresql.conf").write_text("include_dir = 'conf.d'\n")
    (tmp_path/"pg_hba.conf").write_text("original")
    (tmp_path/"other.conf").write_text("preserve")
    host.configure_cluster_files(tmp_path, (source/"drcontrol.conf").read_bytes(),
                                 (source/"pg_hba.conf").read_bytes())
    assert (tmp_path/"pg_hba.conf").read_bytes() == (source/"pg_hba.conf").read_bytes()
    assert (tmp_path/"pg_hba.conf").stat().st_mode & 0o777 == 0o640
    assert (tmp_path/"conf.d/datarelay-control.conf").read_bytes() == (source/"drcontrol.conf").read_bytes()
    assert (tmp_path/"other.conf").read_text() == "preserve"
    with pytest.raises(FileExistsError):
        host.configure_cluster_files(tmp_path, b"replacement", b"replacement")
    assert (tmp_path/"pg_hba.conf").read_bytes() == (source/"pg_hba.conf").read_bytes()


def test_postgres_cluster_writer_requires_included_config_and_regular_hba(tmp_path):
    import install_host as host
    (tmp_path/"conf.d").mkdir()
    (tmp_path/"postgresql.conf").write_text("#include_dir = 'conf.d'\n")
    hba = tmp_path/"pg_hba.conf"
    hba.write_text("original")
    with pytest.raises(tx.RecoveryRequired, match="lacks conf.d"):
        host.configure_cluster_files(tmp_path, b"drop", b"hba")
    assert not list((tmp_path/"conf.d").iterdir())
    assert hba.read_text() == "original"
    hba.unlink()
    outside = tmp_path/"other.conf"
    outside.write_text("preserve")
    hba.symlink_to(outside)
    with pytest.raises(tx.RecoveryRequired, match="HBA"):
        host.configure_cluster_files(tmp_path, b"drop", b"hba")
    assert outside.read_text() == "preserve"


def test_concrete_host_bindings_execute_and_reverse_in_dependency_order(tmp_path):
    import install_host as host
    from types import SimpleNamespace
    events = []
    h = object.__new__(host.FreshHost)
    def event(name, action):
        def run():
            events.append((action, name))
            return not (action == "apply" and name == "health")
        return run
    for phase, apply, undo in (
        ("packages","apply_packages","compensate_packages"),
        ("directories","directories","compensate_directories"),
        ("release","prepare_release","compensate_release"),
        ("configuration","configuration","compensate_configuration"),
        ("database","database","compensate_database"),
        ("migration","migrate","compensate_migration"),
        ("nginx","initial_nginx","compensate_nginx"),
        ("install-state","install_state","compensate_install_state"),
    ):
        setattr(h, apply, event(phase, "apply"))
        setattr(h, undo, event(phase, "undo"))
    h.health = event("health","apply")
    h.units = SimpleNamespace(stage=event("units","apply"), unstage=event("units","undo"),
                              activate=event("activation","apply"), deactivate=event("activation","undo"))
    steps=h.steps()
    assert tuple(step.name for step in steps) == tx.PHASES
    assert tx.execute(tmp_path, **IDENTITY, steps=steps) == 5
    begun=tx.PHASES[:-1]
    assert events == ([("apply",n) for n in begun]
        +[("undo",n) for n in reversed(begun) if n!="health"])
    assert tx.read_json(tmp_path/".install-transaction.json")["status"]=="ROLLED_BACK"


@pytest.mark.parametrize("value,expected", [(0, False), (1, True), (False, False), (True, True)])
def test_cluster_inventory_normalizes_postgresql_common_running(value, expected):
    import install_host as host
    h = object.__new__(host.FreshHost)
    rows = [{"version": "16", "cluster": "main", "running": 1},
            {"version": "16", "cluster": "drcontrol", "port": "55433",
             "pgdata": "/var/lib/postgresql/16/drcontrol", "running": value}]
    h.checked = lambda *args: json.dumps(rows)
    observed = h.cluster_state()
    assert len(observed) == 1
    assert observed[0]["running"] is expected
    assert observed[0]["port"] == "55433"


@pytest.mark.parametrize("value", [None, "", "0", "1", 2, -1, 1.0, [], {}])
def test_cluster_inventory_rejects_unrecognized_running(value):
    import install_host as host
    h = object.__new__(host.FreshHost)
    h.checked = lambda *args: json.dumps([{"version": "16", "cluster": "drcontrol", "running": value}])
    with pytest.raises(tx.RecoveryRequired, match="running"):
        h.cluster_state()


@pytest.mark.parametrize("payload", [{}, [None], ["invalid"], [1]])
def test_cluster_inventory_rejects_malformed_rows(payload):
    import install_host as host
    h = object.__new__(host.FreshHost)
    h.checked = lambda *args: json.dumps(payload)
    with pytest.raises(tx.RecoveryRequired, match="inventory"):
        h.cluster_state()


def test_concrete_host_never_drops_database_on_compensation(tmp_path, monkeypatch):
    import install_host as host
    data, conf = tmp_path/"data",tmp_path/"conf"
    data.mkdir();conf.mkdir()
    (data/"owned-data").write_text("retain")
    monkeypatch.setattr(host,"PGDATA",data)
    monkeypatch.setattr(host,"PGCONF",conf)
    h=object.__new__(host.FreshHost)
    h.dedicated=True
    h.plan={"pg_port":5433}
    receipt={"cluster":"BOOTSTRAPPED","pgdata_identity":host.identity(data),"pgconf_identity":host.identity(conf)}
    h.read=lambda:receipt
    h.update=lambda **values:receipt.update(values)
    calls=[]
    row={"version":"16","cluster":"drcontrol","port":5433,"pgdata":str(data),"running":1}
    def checked(*args, **kwargs):
        if args == ("/usr/bin/pg_lsclusters", "--json"):
            return json.dumps([row])
        calls.append(args)
        assert receipt["cluster"]=="STOPPING_RETAINED"
        row["running"]=0
    h.checked=checked
    assert h.compensate_database() is tx.Compensation.RETAINED
    assert calls==[("/usr/bin/systemctl","stop",host.PGUNIT)]
    assert receipt["cluster"]=="STOPPED_RETAINED"
    assert h.compensate_database() is tx.Compensation.RETAINED
    assert len(calls)==1
    assert (data/"owned-data").read_text()=="retain"
    row["port"]=5434
    with pytest.raises(tx.RecoveryRequired, match="inventory changed"):
        h.compensate_database()
    assert len(calls)==1


def test_external_migration_compensation_never_claims_database_restore():
    import install_host as host
    from types import SimpleNamespace
    h=object.__new__(host.FreshHost)
    h.dedicated=False
    h.read=lambda:{"migration_started":True}
    h.units=SimpleNamespace(stop_migration=lambda:True)
    assert h.compensate_migration() is tx.Compensation.RETAINED
    assert h.compensate_database() is tx.Compensation.RETAINED
    h.units.stop_migration=lambda:False
    assert h.compensate_migration() is False



def test_final_install_state_writes_only_pinned_inode_and_marks_failed_commit(tmp_path, monkeypatch):
    import install_host as host
    import os
    monkeypatch.setattr(host, "STATE", tmp_path)
    h=object.__new__(host.FreshHost)
    h.doc={"version":"1.0.0","artifact_sha256":"a"*64}
    record=host.exclusive_file(tmp_path,"install-state.json",b'{"status":"INSTALLING"}',
                               uid=os.geteuid(),gid=os.getegid(),mode=0o600)
    receipt={"state_file":record}
    h.read=lambda:receipt
    h.update=lambda **values:receipt.update(values)
    h.verify_directory=lambda path:host.identity(path)
    assert h.write_install_state({"status":"INSTALL_VERIFIED"})
    assert json.loads((tmp_path/"install-state.json").read_text())=={"status":"INSTALL_VERIFIED"}
    assert h.compensate_install_state()
    assert json.loads((tmp_path/"install-state.json").read_text())["status"]=="RECOVERY_REQUIRED"
    (tmp_path/"install-state.json").rename(tmp_path/"old")
    (tmp_path/"install-state.json").write_text("operator file")
    with pytest.raises(tx.RecoveryRequired,match="identity changed"):
        h.write_install_state({"status":"INSTALL_VERIFIED"})
    assert (tmp_path/"install-state.json").read_text()=="operator file"



def test_bootstrap_certificate_address_selection():
    import install_host as host
    observation=[{"addr_info":[
        {"scope":"host","family":"inet","local":"127.0.0.1"},
        {"scope":"global","family":"inet","local":"192.0.2.25"},
        {"scope":"global","family":"inet6","local":"2001:db8::25"},
        {"scope":"link","family":"inet6","local":"fe80::1"},
        {"scope":"global","family":"inet6","local":"ff02::1"},
        {"scope":"global","family":"inet","local":"192.0.2.25"},
    ]}]
    assert host.certificate_addresses(observation)==["192.0.2.25","2001:db8::25"]


@pytest.mark.parametrize("change", ["marks", "missing-marks", "status", "legacy", "effect"])
def test_package_recovery_requires_complete_unchanged_state(tmp_path, monkeypatch, change):
    import install_packages as packages
    status = tmp_path / "status"
    marks = tmp_path / "extended_states"
    status.write_text("installed")
    marks.write_text("auto")
    monkeypatch.setattr(packages, "DPKG_STATUS", status)
    monkeypatch.setattr(packages, "EXTENDED_STATES", marks)
    receipt = {"schema_version": 2, "guards": [], "directories": [],
               "before_package_state": packages.package_state(), "effect_started": False}
    path = tmp_path / ".install-packages.json"
    tx.atomic_json(path, receipt)
    assert packages.compensate_packages(tmp_path)
    if change == "marks":
        marks.write_text("manual")
    elif change == "missing-marks":
        marks.unlink()
    elif change == "status":
        status.write_text("changed")
    elif change == "legacy":
        receipt["schema_version"] = 1
    else:
        receipt["effect_started"] = True
    tx.atomic_json(path, receipt)
    assert not packages.compensate_packages(tmp_path)


def test_package_state_distinguishes_missing_from_empty_marks(tmp_path, monkeypatch):
    import install_packages as packages
    status = tmp_path / "status"
    marks = tmp_path / "extended_states"
    status.write_text("installed")
    monkeypatch.setattr(packages, "DPKG_STATUS", status)
    monkeypatch.setattr(packages, "EXTENDED_STATES", marks)
    missing = packages.package_state()
    marks.touch()
    assert missing["extended_states_sha256"] is None
    assert packages.package_state() != missing


@pytest.mark.parametrize("change", [
    "version", "old-arch", "new-arch", "remove", "unknown", "duplicate",
    "missing", "tampered", "wrong-path", "legacy-protocol",
])
def test_apt_locked_protocol_rejects_changed_operations(tmp_path, change):
    import install_packages as packages
    archive = tmp_path / "fixture.deb"
    archive.write_bytes(b"approved bytes")
    actions = [{"package": "fixture", "previous": "1.0", "candidate": "2.0"}]
    archives = {"fixture": {"path": str(archive), "sha256": packages.digest(archive),
                            "architecture": "amd64"}}
    unpack = f"fixture 1.0 amd64 none < 2.0 amd64 none {archive}"
    configure = "fixture 1.0 amd64 none < 2.0 amd64 none **CONFIGURE**"
    header = "VERSION 3\nfixture=setting\n\n"
    packages.validate_apt_protocol(header + unpack + "\n" + configure, actions, archives)
    if change == "version":
        unpack = unpack.replace("< 2.0", "< 3.0")
    elif change == "old-arch":
        unpack = unpack.replace("1.0 amd64", "1.0 i386")
    elif change == "new-arch":
        configure = configure.replace("2.0 amd64", "2.0 i386")
    elif change == "remove":
        configure = configure.replace("**CONFIGURE**", "**REMOVE**")
    elif change == "unknown":
        configure = configure.replace("fixture ", "other ", 1)
    elif change == "duplicate":
        configure += "\n" + configure
    elif change == "missing":
        unpack = configure
    elif change == "tampered":
        archive.write_bytes(b"changed")
    elif change == "wrong-path":
        unpack = unpack.replace(str(archive), str(tmp_path / "other.deb"))
    else:
        header = header.replace("VERSION 3", "VERSION 2")
    with pytest.raises(tx.RecoveryRequired):
        packages.validate_apt_protocol(header + unpack + "\n" + configure, actions, archives)


@pytest.mark.parametrize("busy", ["lock-frontend", "lock"])
def test_apt_fallback_cleanup_preserves_guards_while_package_manager_busy(tmp_path, monkeypatch, busy):
    import subprocess
    import sys
    import install_packages as packages
    status = tmp_path / "status"
    status.touch()
    for name in ("lock-frontend", "lock"):
        (tmp_path / name).touch()
    policy = tmp_path / "policy-rc.d"
    monkeypatch.setattr(packages, "DPKG_STATUS", status)
    monkeypatch.setattr(packages, "POLICY", policy)
    receipt = {"schema_version": 2, "guards": [], "directories": [],
               "effect_started": True}
    packages.guard_file(policy, b"fixture guard", 0o755, receipt, tmp_path / "receipt")
    # POSIX locks are per-process; a separate fixture process must hold it.
    child = subprocess.Popen([sys.executable, "-c",
        "import fcntl,sys; f=open(sys.argv[1],'r+'); "
        "fcntl.lockf(f,fcntl.LOCK_EX); print('locked',flush=True); sys.stdin.read()",
        str(tmp_path / busy)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "locked"
        with pytest.raises(tx.RecoveryRequired, match="package manager still active"):
            packages.reconcile_guards(receipt)
        assert policy.read_bytes() == b"fixture guard"
    finally:
        child.communicate(timeout=5)
    packages.reconcile_guards(receipt)
    assert not policy.exists()


@pytest.mark.parametrize("present", [False, True])
def test_package_working_marks_snapshot_preserves_live_file(tmp_path, monkeypatch, present):
    import install_packages as packages
    status = tmp_path / "status"
    status.touch()
    marks = tmp_path / "extended_states"
    if present:
        marks.write_bytes(b"Package: old\nArchitecture: amd64\nAuto-Installed: 1\n\n")
    monkeypatch.setattr(packages, "DPKG_STATUS", status)
    monkeypatch.setattr(packages, "EXTENDED_STATES", marks)
    before = packages.package_state()
    working = packages.stage_package_marks(tmp_path, before["extended_states_sha256"])
    receipt = {"before_package_state": before, "working_marks": working}
    packages.validate_staged_marks(receipt)
    path = Path(working["path"])
    path.write_bytes(b"changed private bookkeeping")
    packages.verify_host_marks(receipt)
    assert marks.exists() == present
    with pytest.raises(tx.RecoveryRequired, match="private APT marks changed"):
        packages.validate_staged_marks(receipt)
    marks.write_bytes(b"operator change")
    with pytest.raises(tx.RecoveryRequired, match="host APT marks changed"):
        packages.verify_host_marks(receipt)
    with pytest.raises(tx.RecoveryRequired, match="APT marks changed before staging"):
        packages.stage_package_marks(tmp_path, before["extended_states_sha256"])
    assert marks.read_bytes() == b"operator change"


def test_retained_effects_continue_safe_earlier_cleanup_and_never_exit_five(tmp_path):
    steps, events = fixture_steps(tmp_path, fail="activation")
    retained = {"database", "configuration", "release", "directories"}
    for i, step in enumerate(steps):
        if step.name in retained:
            def keep(name=step.name):
                events.append(("retain", name))
                assert (tmp_path / ("owned-" + name)).is_file()
                return tx.Compensation.RETAINED
            steps[i] = tx.Step(step.name, step.apply, keep)
    assert tx.execute(tmp_path, **IDENTITY, steps=steps) == 6
    journal = tmp_path / ".install-transaction.json"
    state = tx.read_json(journal)
    assert state["status"] == "RECOVERY_REQUIRED"
    assert {row["name"] for row in state["phases"] if row["status"] == "RETAINED"} == retained
    assert events[-1] == ("undo", "packages")
    assert {p.name for p in tmp_path.glob("owned-*")} == {"owned-" + n for n in retained}
    events.clear()
    assert tx.recover(tmp_path, **IDENTITY, steps=steps) == 6
    assert events == [("retain", n) for n in reversed(tx.PHASES) if n in retained]


def test_unknown_runtime_failure_cannot_be_reclassified_as_retained(tmp_path):
    steps, events = fixture_steps(tmp_path, fail="activation")
    i = tx.PHASES.index("activation")
    steps[i] = tx.Step("activation", steps[i].apply, lambda: tx.Compensation.RETAINED)
    assert tx.execute(tmp_path, **IDENTITY, steps=steps) == 6
    state = tx.read_json(tmp_path / ".install-transaction.json")
    assert state["phases"][-1]["status"] == "RECOVERY_REQUIRED"
    assert (tmp_path / "owned-database").exists()


def test_unknown_earlier_effect_still_stops_after_retained(tmp_path):
    steps, events = fixture_steps(tmp_path, fail="activation", compensation_fail="configuration")
    i = tx.PHASES.index("database")
    steps[i] = tx.Step("database", steps[i].apply, lambda: tx.Compensation.RETAINED)
    assert tx.execute(tmp_path, **IDENTITY, steps=steps) == 6
    rows = {r["name"]:r["status"] for r in tx.read_json(tmp_path / ".install-transaction.json")["phases"]}
    assert rows["database"] == "RETAINED"
    assert rows["configuration"] == "RECOVERY_REQUIRED"
    assert rows["packages"] == "APPLIED"
    assert events[-1] == ("undo", "configuration")


def test_concrete_retained_config_release_refuse_unknown_identity(tmp_path):
    import install_host as host
    h = object.__new__(host.FreshHost)
    h.config = tmp_path / "config"
    h.release = tmp_path / "release"
    h.config.write_text("keep secrets")
    h.release.mkdir()
    receipt = {"config_identity": host.identity(h.config),
               "release_status": "PREPARED", "release_identity": host.identity(h.release)}
    h.read = lambda:receipt
    assert h.compensate_configuration() is tx.Compensation.RETAINED
    assert h.compensate_release() is tx.Compensation.RETAINED
    h.config.rename(tmp_path / "old-config")
    h.config.write_text("operator replacement")
    receipt["release_status"] = "PREPARING"
    assert h.compensate_configuration() is False
    assert h.compensate_release() is False
    assert h.config.read_text() == "operator replacement"


def test_concrete_recovery_binds_host_receipt_without_replaying_apply(tmp_path, monkeypatch):
    import install_host as host
    monkeypatch.setattr(host, "ROOT", tmp_path)
    monkeypatch.setattr(host.prepare.verifier, "verify_inventory", lambda path: None)
    plan = {"mode": "dedicated"}
    identity = {**IDENTITY, "plan_digest": host.plan_digest(plan)}
    h = object.__new__(host.FreshHost)
    h.dedicated = True
    h.payload = tmp_path
    h.plan = plan
    h.doc = {"version": identity["version"], "artifact_sha256": identity["digest"]}
    h.receipt = tmp_path / ".install-host.json"
    h.begin = lambda: pytest.fail("fresh admission must not replay")
    steps, events = fixture_steps(tmp_path, interrupted="database")
    h.steps = lambda: steps
    with pytest.raises(KeyboardInterrupt):
        tx.execute(tmp_path, **identity, steps=steps)
    original = tx.read_json(tmp_path / ".install-transaction.json")
    tx.atomic_json(h.receipt, {"schema_version": 1, "version": "9.9.9",
                            "artifact_sha256": identity["digest"],
                            "plan_sha256": identity["plan_digest"]})
    events.clear()
    with pytest.raises(tx.RecoveryRequired, match="admission"):
        h.recover()
    assert events == []
    assert tx.read_json(tmp_path / ".install-transaction.json") == original
    receipt = tx.read_json(h.receipt)
    receipt["version"] = identity["version"]
    tx.atomic_json(h.receipt, receipt)
    assert h.recover() == 5
    assert all(kind == "undo" for kind, name in events)


def test_retained_cluster_requires_observed_stop_not_command_success(tmp_path, monkeypatch):
    import install_host as host
    data, conf = tmp_path/"data", tmp_path/"conf"
    data.mkdir(); conf.mkdir()
    monkeypatch.setattr(host, "PGDATA", data)
    monkeypatch.setattr(host, "PGCONF", conf)
    h = object.__new__(host.FreshHost)
    h.dedicated = True
    h.plan = {"pg_port": 5433}
    receipt = {"cluster": "BOOTSTRAPPED", "pgdata_identity": host.identity(data),
               "pgconf_identity": host.identity(conf)}
    h.read = lambda: receipt
    h.update = lambda **values: receipt.update(values)
    h.cluster_state = lambda: [{"port": 5433, "pgdata": str(data), "running": True}]
    h.checked = lambda *args, **kwargs: ""
    with pytest.raises(tx.RecoveryRequired, match="still running"):
        h.compensate_database()
    assert receipt["cluster"] == "STOPPING_RETAINED"


def test_concrete_directory_retention_checks_identity_and_never_removes_data(tmp_path, monkeypatch):
    import install_host as host
    from types import SimpleNamespace
    state = tmp_path / "state"
    state.mkdir()
    data = state / "user-data"
    data.write_text("preserve")
    monkeypatch.setattr(host, "STATE", state)
    monkeypatch.setattr(host.pwd, "getpwnam", lambda name: SimpleNamespace(
        pw_uid=1234, pw_gid=1234, pw_dir=str(state), pw_shell="/usr/sbin/nologin"))
    monkeypatch.setattr(host.grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=1234))
    receipt = {"account": "CREATED", "service_uid": 1234, "service_gid": 1234,
               "directories": {str(state): {"status": "CREATED", "identity": host.identity(state)}}}
    h = object.__new__(host.FreshHost)
    h.read = lambda: receipt
    assert h.compensate_directories() is tx.Compensation.RETAINED
    assert data.read_text() == "preserve"
    receipt["directories"][str(state)]["status"] = "CREATING"
    assert h.compensate_directories() is False
    receipt["account"] = "CREATING_USER"
    assert h.compensate_directories() is False
    assert data.read_text() == "preserve"


def test_external_plan_does_not_reserve_local_database_listener():
    module = load_plan()
    args = dict(http=18080, https=18443, pg=55433, name="control.example.invalid",
                reserved=module.reserved_ports(ROOT), listeners={55433: [{"postgres"}]},
                cluster_ports={55433})
    with pytest.raises(ValueError, match="already in use"):
        module.check_ports(**args)
    assert module.check_ports(**args, mode="external") == []
    args["listeners"][18000] = [{"other"}]
    with pytest.raises(ValueError, match="already in use"):
        module.check_ports(**args, mode="external")


@pytest.mark.parametrize("package", ["postgresql", "postgresql-16", "postgresql-16-extra",
                                    "postgresql-common", "postgresql-17:amd64"])
def test_external_plan_never_changes_server_packages(package):
    import install_packages as packages
    with pytest.raises(ValueError, match="local PostgreSQL server"):
        packages.planner.validate_mode_actions([{"package": package}], "external")
    assert packages.planner.validate_mode_actions(
        [{"package": "postgresql-client-16"}, {"package": "postgresql-client-common"}],
        "external")


@pytest.mark.parametrize("query", ["host=other", "port=5555", "dbname=other", "user=other",
                                  "options=-csearch_path%3Dother", "sslmode=require&sslmode=disable",
                                  "service=other", "password=secret"])
def test_external_database_rejects_endpoint_overrides(query):
    import install_database as db
    with pytest.raises(ValueError, match="unsupported or ambiguous"):
        db.validate_url("postgresql://fixture:password@db.example.invalid/app?" + query)


def test_external_host_admission_and_migration_bind_config_without_cluster_commands(tmp_path, monkeypatch):
    import install_host as host
    from types import SimpleNamespace
    url = "postgresql://fixture:password@db.example.invalid/app"
    h = object.__new__(host.FreshHost)
    h.dedicated = False
    h.database_url = url
    h.release = tmp_path
    h.config = tmp_path / "datarelay-control.env"
    h.config.write_text("fixture protected config")
    h.verify_directory = lambda path: None
    receipt = {"config_identity": host.identity(h.config),
               "config_sha256": host.packages.digest(h.config)}
    h.read = lambda: receipt
    h.update = lambda **values: receipt.update(values)
    h.checked = lambda *args, **kwargs: pytest.fail("external mode must not control local cluster")
    h.cluster_state = lambda: pytest.fail("external mode must not enumerate local cluster")
    monkeypatch.setattr(host.database, "read_config", lambda *args: {"DATABASE_URL": url})
    calls = []
    monkeypatch.setattr(host.database, "admit_database",
                        lambda *args: calls.append("admit") or {"ok": True})
    h.units = SimpleNamespace(migrate=lambda: calls.append("migrate") or True,
                              stop_migration=lambda: True)
    with pytest.raises(tx.RecoveryRequired, match="admission missing"):
        h.migrate()
    assert h.database()
    assert h.migrate()
    assert calls == ["admit", "migrate"]
    assert receipt["external_admitted"] and receipt["migration_started"]
    assert h.compensate_migration() is tx.Compensation.RETAINED
    assert h.compensate_database() is tx.Compensation.RETAINED
    h.config.write_text("changed config in same inode")
    with pytest.raises(tx.RecoveryRequired, match="configuration changed"):
        h.migrate()
    assert calls == ["admit", "migrate"]


def test_external_unit_plan_has_no_dedicated_postgres_dependency():
    import install_service as services
    files = services.expected_files(ROOT, dedicated=False)
    assert set(files) == {("unit", unit) for unit in (*services.UNITS, *services.APPLY_UNITS)} | {("tmpfiles", services.TMPFILES)}
    assert all(b"postgresql@16-drcontrol.service" not in data for data in files.values())


@pytest.mark.parametrize("change", ["partial-journal", "projection", "receipt", "inode", "mode", "pending-repair", "pending-unit-repair", "pending-runtime-repair", "wrong-unit-binding", "pending-restore"])
def test_committed_install_record_requires_all_bound_evidence(tmp_path, change):
    import install_host as host
    import os
    root, state = tmp_path/"journal", tmp_path/"state"
    root.mkdir(); state.mkdir()
    steps, _ = fixture_steps(root)
    assert tx.execute(root, **IDENTITY, steps=steps) == 0
    record = {"schema_version":2, "status":"INSTALL_VERIFIED", "result":"success",
              "version":IDENTITY["version"], "artifact_sha256":IDENTITY["digest"],
              "plan_sha256":IDENTITY["plan_digest"], "mode":IDENTITY["mode"]}
    body = (json.dumps(record, sort_keys=True, indent=2)+"\n").encode()
    owned = host.exclusive_file(state, "install-state.json", body,
                               uid=os.geteuid(), gid=os.getegid(), mode=0o600)
    for name in (".install-packages.json", ".install-units.json", ".install-nginx.json"):
        tx.atomic_json(root/name, {"fixture":name})
    tx.atomic_json(root/".install-host.json", {"schema_version":1, "final_state":"VERIFIED",
        "version":record["version"], "artifact_sha256":record["artifact_sha256"],
        "plan_sha256":record["plan_sha256"], "state_file":owned,
        "directories":{str(state):{"status":"CREATED", "identity":host.identity(state)}},
        "projection_sha256":host.projection_digest(record),
        "resource_receipts":host.resource_receipt_digests(root)})
    assert host.committed_install_record(root, state) == record
    path = state/"install-state.json"
    if change == "partial-journal":
        journal = tx.read_json(root/".install-transaction.json")
        journal["phases"].pop()
        tx.atomic_json(root/".install-transaction.json", journal)
    elif change == "projection":
        path.write_text("modified")
    elif change == "receipt":
        tx.atomic_json(root/".install-units.json", {"fixture":"changed"})
    elif change == "inode":
        path.rename(state/"old")
        path.write_bytes(body); path.chmod(0o600)
    elif change == "pending-repair":
        receipt = tx.read_json(root/".install-host.json")
        receipt["current_repair"] = {"status":"PUBLISHING"}
        tx.atomic_json(root/".install-host.json", receipt)
        with tx.exclusive(root):
            assert host._committed_install_record_locked(root, state, allow_current_repair=True) == record
    elif change == "pending-restore":
        receipt = tx.read_json(root/".install-host.json")
        receipt["restore"] = {k:record[k] for k in ("version","artifact_sha256","plan_sha256")}
        receipt["restore"].update(status="RUNNING",phase="RESTORING")
        tx.atomic_json(root/".install-host.json",receipt)
        with tx.exclusive(root):
            assert host._committed_install_record_locked(root,state,allow_restore=True) == record
    elif change in ("pending-unit-repair", "pending-runtime-repair", "wrong-unit-binding"):
        receipt = tx.read_json(root/".install-host.json")
        runtime = change == "pending-runtime-repair"
        field = "runtime_repair" if runtime else "unit_repair"
        receipt[field] = {k: record[k] for k in ("version", "artifact_sha256", "plan_sha256")}
        receipt[field].update(status="STARTING" if runtime else "PUBLISHING")
        if not runtime:
            receipt[field]["files"] = []
        if change == "wrong-unit-binding":
            receipt[field]["version"] = "9.9.9"
        tx.atomic_json(root/".install-host.json", receipt)
        with tx.exclusive(root):
            if change == "wrong-unit-binding":
                with pytest.raises(tx.RecoveryRequired):
                    host._committed_install_record_locked(root, state, allow_unit_repair=True)
            else:
                assert host._committed_install_record_locked(root, state, **{
                    "allow_runtime_repair" if runtime else "allow_unit_repair":True}) == record
    else:
        path.chmod(0o644)
    with pytest.raises(tx.RecoveryRequired):
        host.committed_install_record(root, state)


def test_complete_unit_evidence_is_read_only_and_rejects_drift(tmp_path):
    import install_service as svc
    systemd, tmpfiles, journal = (tmp_path/name for name in ("systemd", "tmpfiles", "journal"))
    for path in (systemd, tmpfiles, journal):
        path.mkdir()
    assert svc.stage_files(ROOT, journal, dedicated=False, systemd=systemd, tmpfiles=tmpfiles)
    files = svc.verify_published_files(ROOT, journal, dedicated=False, systemd=systemd, tmpfiles=tmpfiles)
    assert len(files) == 7
    path = systemd/svc.API
    path.write_text("operator replacement")
    with pytest.raises(tx.RecoveryRequired, match="published unit evidence"):
        svc.verify_published_files(ROOT, journal, dedicated=False, systemd=systemd, tmpfiles=tmpfiles)
    assert path.read_text() == "operator replacement"


def test_install_state_commit_binds_projection_and_receipts(tmp_path, monkeypatch):
    import install_host as host
    import os
    root, state = tmp_path/"journal", tmp_path/"state"
    root.mkdir(); state.mkdir()
    monkeypatch.setattr(host, "ROOT", root)
    monkeypatch.setattr(host, "STATE", state)
    h = object.__new__(host.FreshHost)
    h.doc = {"version":"1.0.0", "artifact_sha256":"a"*64}
    h.plan = {"mode":"external", "packages":[], "http_port":18080,
              "https_port":18443, "pg_port":55433, "api_port":18000,
              "server_name":"control.example.invalid"}
    h.dedicated = False
    h.receipt = root/".install-host.json"
    h.collect_install_evidence = lambda: ["/fixture/config", "/fixture/unit"]
    h.verify_directory = lambda path:host.identity(path)
    owned = host.exclusive_file(state, "install-state.json", b'{"status":"INSTALLING"}',
                               uid=os.geteuid(), gid=os.getegid(), mode=0o600)
    for name in (".install-packages.json", ".install-units.json", ".install-nginx.json"):
        tx.atomic_json(root/name, {"fixture":name})
    h.save({"schema_version":1, **h.doc, "plan_sha256":host.plan_digest(h.plan),
            "state_file":owned, "directories":{str(state):{"status":"CREATED", "identity":host.identity(state)}}})
    steps, _ = fixture_steps(root)
    def final():
        assert h.install_state()
        assert h.read()["final_state"] == "VERIFIED"
        return True
    steps[-1] = tx.Step("install-state", final, h.compensate_install_state)
    assert tx.execute(root, version=h.doc["version"], digest=h.doc["artifact_sha256"],
                      mode="external", plan_digest=host.plan_digest(h.plan), steps=steps) == 0
    result = host.committed_install_record(root, state)
    assert result["files"] == ["/fixture/config", "/fixture/unit"]
    assert result["cluster_created"] is False
    assert "DATABASE_URL" not in json.dumps(result)


def test_verified_projection_before_commit_is_not_completed_install(tmp_path, monkeypatch):
    import install_host as host
    import os
    root, state = tmp_path/"journal", tmp_path/"state"
    root.mkdir(); state.mkdir()
    monkeypatch.setattr(host, "STATE", state)
    h = object.__new__(host.FreshHost)
    h.doc = {"version":"1.0.0", "artifact_sha256":"a"*64}
    h.receipt = root/".install-host.json"
    h.verify_directory = lambda path:host.identity(path)
    owned = host.exclusive_file(state, "install-state.json", b'{"status":"INSTALLING"}',
                               uid=os.geteuid(), gid=os.getegid(), mode=0o600)
    h.save({"schema_version":1, **h.doc, "plan_sha256":"b"*64, "state_file":owned})
    steps, _ = fixture_steps(root)
    def interrupted():
        assert h.write_install_state({"status":"INSTALL_VERIFIED", "result":"success"})
        raise KeyboardInterrupt()
    steps[-1] = tx.Step("install-state", interrupted, h.compensate_install_state)
    with pytest.raises(KeyboardInterrupt):
        tx.execute(root, **IDENTITY, steps=steps)
    with pytest.raises(tx.RecoveryRequired, match="committed installation evidence"):
        host.committed_install_record(root, state)
    assert tx.recover(root, **IDENTITY, steps=steps) == 5
    assert json.loads((state/"install-state.json").read_text())["status"] == "RECOVERY_REQUIRED"


@pytest.mark.parametrize("case,expected", [
    ("healthy", "ALREADY_INSTALLED"),
    ("version", "UPGRADE_REQUIRED"),
    ("artifact", "RECOVERY_REQUIRED"),
    ("plan", "RECOVERY_REQUIRED"),
    ("resources", "RECOVERY_REQUIRED"),
    ("packages", "RECOVERY_REQUIRED"),
    ("database", "RECOVERY_REQUIRED"),
    ("https", "RECOVERY_REQUIRED"),
])
def test_same_version_admission_checks_live_state_without_effects(tmp_path, monkeypatch, case, expected):
    import install_host as host
    h = object.__new__(host.FreshHost)
    h.payload = tmp_path
    h.workspace = tmp_path
    h.release = tmp_path / "release"
    h.config = tmp_path / "config"
    h.config.write_text("preserve credentials")
    h.plan = {"mode": "external", "https_port": 18443, "server_name": "_"}
    h.doc = {"version": "1.0.0", "artifact_sha256": "a"*64}
    record = {**h.doc, "plan_sha256": host.plan_digest(h.plan), "mode": "external"}
    if case == "version":
        record["version"] = "1.0.1"
    elif case == "artifact":
        record["artifact_sha256"] = "b"*64
    elif case == "plan":
        record["plan_sha256"] = "c"*64
    monkeypatch.setattr(host, "ROOT", tmp_path)
    monkeypatch.setattr(host.prepare.verifier, "verify_inventory", lambda path: None)
    monkeypatch.setattr(host, "_committed_install_record_locked", lambda *args: record)
    calls = []
    def resources():
        calls.append("resources")
        if case == "resources":
            raise tx.RecoveryRequired("operator configuration changed")
        return [str(h.config)]
    h.collect_install_evidence = resources
    def plan(*args, **kwargs):
        calls.append("packages")
        assert kwargs["mode"] == "external"
        return {"install_actions": ["missing"] if case == "packages" else []}
    monkeypatch.setattr(host.packages.planner, "plan", plan)
    def migration(*args, **kwargs):
        calls.append("database")
        assert kwargs["fresh"] is False
        return {"db_revision_is_head": case != "database"}
    monkeypatch.setattr(host.database, "migration_check", migration)
    def https(**kwargs):
        calls.append("https")
        assert kwargs["password"] is None
        return case != "https"
    monkeypatch.setattr(host.nginx, "verify_https", https)
    monkeypatch.setattr(host.nginx, "live_http_only_port", lambda: None)
    monkeypatch.setattr(host, "loopback_pins", lambda state: None)
    h.read = lambda: {}
    h.begin = lambda: pytest.fail("fresh admission must not run")
    h.steps = lambda: pytest.fail("apply must not run")
    result = h.reinstall_admission()
    assert result["status"] == expected and result["changed"] is False
    order = ["resources", "packages", "database", "https"]
    assert calls == (order if case == "healthy" else
                     order[:order.index(case)+1] if case in order else [])
    assert h.config.read_text() == "preserve credentials"


def test_canonical_bootstrap_import_does_not_write_to_sealed_release(tmp_path):
    import install_database as db
    release = tmp_path / "release"
    script = release / "scripts/release/bootstrap_env_secrets.py"
    script.parent.mkdir(parents=True)
    script.write_text("value = 1\n")
    before = sorted(p.relative_to(release) for p in release.rglob("*"))
    assert db.bootstrap_module(release).value == 1
    assert sorted(p.relative_to(release) for p in release.rglob("*")) == before


@pytest.mark.parametrize("case", ["success", "healthy", "other", "operator-file",
                                  "drift", "failed-health", "interrupted", "race"])
def test_bounded_current_repair_preserves_operator_state(tmp_path, monkeypatch, case):
    import install_host as host
    from types import SimpleNamespace
    root = tmp_path
    release = root / "releases/1.0.0"
    release.mkdir(parents=True)
    (release / "marker").write_text("verified")
    (root / "releases/1.0.1").mkdir()
    config = root / "config"
    config.write_text("preserved credentials")
    h = object.__new__(host.FreshHost)
    h.payload = root
    h.release = release
    h.plan = {"mode": "external"}
    h.doc = {"version": "1.0.0", "artifact_sha256": "a"*64}
    h.units = SimpleNamespace(target="releases/1.0.0")
    h.receipt = root / ".install-host.json"
    record = {**h.doc, "plan_sha256": host.plan_digest(h.plan), "mode": "external"}
    h.save({})
    monkeypatch.setattr(host, "ROOT", root)
    monkeypatch.setattr(host.prepare.verifier, "verify_inventory", lambda path: None)
    monkeypatch.setattr(host, "_committed_install_record_locked",
                        lambda *args, **kwargs: record)
    h.begin = lambda: pytest.fail("fresh install replay")
    h.steps = lambda: pytest.fail("effect replay")
    calls = []
    def check(**kwargs):
        calls.append(kwargs)
        return "installed resources" if case == "drift" else None
    h.live_install_failure = check
    h.reinstall_health = lambda: case != "failed-health"
    if case in ("healthy", "interrupted"):
        (root / "current").symlink_to(h.units.target)
    elif case == "other":
        (root / "current").symlink_to("releases/1.0.1")
    elif case == "operator-file":
        (root / "current").write_text("operator")
    if case == "interrupted":
        h.update(current_repair={**h.doc, "plan_sha256": record["plan_sha256"],
                                 "target": h.units.target, "status": "PUBLISHING"})
    if case == "race":
        original = tx.switch_current
        def racing(root, **kwargs):
            (root/"current").write_text("operator during repair")
            return original(root, **kwargs)
        monkeypatch.setattr(tx, "switch_current", racing)
    result = h.repair_current()
    assert result["status"] == ({"success":"REPAIRED", "healthy":"ALREADY_INSTALLED",
                                "interrupted":"REPAIRED"}.get(case,"RECOVERY_REQUIRED"))
    assert result["changed"] is (case in ("success", "failed-health"))
    assert config.read_text() == "preserved credentials"
    assert (release / "marker").read_text() == "verified"
    if case in ("success", "interrupted"):
        assert h.read()["current_repair"]["status"] == "VERIFIED"
        assert h.repair_current()["status"] == "ALREADY_INSTALLED"
    elif case in ("failed-health", "race"):
        assert h.read()["current_repair"]["status"] == "RECOVERY_REQUIRED"
    if case == "failed-health":
        assert tx.current_target(root) == h.units.target
        h.reinstall_health = lambda: True
        assert h.repair_current()["reconciled"] is True
    elif case == "other":
        assert tx.current_target(root) == "releases/1.0.1"
    elif case in ("operator-file", "race"):
        assert (root/"current").read_text().startswith("operator")
    elif case == "drift":
        assert not (root/"current").exists()
        assert not h.read()


def test_current_create_never_overwrites_racing_file(tmp_path, monkeypatch):
    release = tmp_path / "releases/1.0.0"
    release.mkdir(parents=True)
    original = Path.symlink_to
    def race(path, target, **kwargs):
        if path == tmp_path / "current":
            path.write_text("operator")
        return original(path, target, **kwargs)
    monkeypatch.setattr(Path, "symlink_to", race)
    with tx.exclusive(tmp_path):
        with pytest.raises(tx.RecoveryRequired, match="appeared during creation"):
            tx.switch_current(tmp_path, expected=None, target="releases/1.0.0")
    assert (tmp_path/"current").read_text() == "operator"


def test_original_plan_recovery_uses_exact_digest(tmp_path, monkeypatch):
    import install_host as host
    plan = {"mode":"external", "packages":[]}
    record = {"plan_sha256":host.plan_digest(plan)}
    tx.atomic_json(tmp_path/".install-host.json", {"install_plan":plan})
    monkeypatch.setattr(host, "_committed_install_record_locked", lambda *args, **kwargs: record)
    assert host.original_install_plan(tmp_path, tmp_path) == plan
    tx.atomic_json(tmp_path/".install-host.json", {"install_plan":{**plan,"mode":"dedicated"}})
    with pytest.raises(tx.RecoveryRequired, match="plan unavailable or changed"):
        host.original_install_plan(tmp_path, tmp_path)
    tx.atomic_json(tmp_path/".install-host.json", {})
    with pytest.raises(tx.RecoveryRequired, match="plan unavailable or changed"):
        host.original_install_plan(tmp_path, tmp_path)


@pytest.mark.parametrize("case", ["healthy", "missing", "multiple", "foreign", "identical",
    "symlink", "race", "interrupted", "prelink", "failed-health", "missing-parent"])
def test_missing_unit_repair_is_no_replace_and_reconciles_durable_intent(tmp_path, monkeypatch, case):
    import install_host as host
    import install_service as svc
    root, systemd, tmpfiles = (tmp_path/name for name in ("journal", "systemd", "tmpfiles"))
    for path in (root, systemd, tmpfiles):
        path.mkdir()
    dedicated = case == "missing-parent"
    assert svc.stage_files(ROOT, root, dedicated=dedicated, systemd=systemd, tmpfiles=tmpfiles)
    original = (root/".install-units.json").read_bytes()
    h = object.__new__(host.FreshHost)
    h.payload, h.release, h.receipt = root, ROOT, root/".install-host.json"
    h.dedicated = dedicated
    h.doc = {"version":"1.0.0", "artifact_sha256":"a"*64}
    h.plan = {"mode":"dedicated" if dedicated else "external"}
    record = {**h.doc, "plan_sha256":host.plan_digest(h.plan), "mode":h.plan["mode"]}
    h.save({})
    monkeypatch.setattr(host, "ROOT", root)
    monkeypatch.setattr(host.prepare.verifier, "verify_inventory", lambda path: None)
    monkeypatch.setattr(host, "_committed_install_record_locked", lambda *args, **kwargs: record)
    inspect = svc.inspect_published_files
    repair = svc.repair_missing_files
    monkeypatch.setattr(svc, "inspect_published_files", lambda *args, **kw: inspect(
        *args, **{**kw, "systemd":systemd, "tmpfiles":tmpfiles}))
    monkeypatch.setattr(svc, "repair_missing_files", lambda *args, **kw: repair(
        *args, **{**kw, "systemd":systemd, "tmpfiles":tmpfiles}))
    def live_check(*, allow_missing_units=False):
        try:
            inspect(ROOT, root, dedicated=dedicated, systemd=systemd, tmpfiles=tmpfiles,
                    replacements=h.read().get("unit_repair",{}).get("files",[]),
                    allow_missing=allow_missing_units)
        except (OSError, ValueError, tx.RecoveryRequired):
            return "installed resources"
        return "HTTPS health" if case == "failed-health" and not allow_missing_units else None
    h.live_install_failure = live_check
    h.begin = lambda: pytest.fail("fresh install replay")
    h.steps = lambda: pytest.fail("effect replay")
    victim = systemd/svc.API
    original_bytes = victim.read_bytes()
    other = tmpfiles/svc.TMPFILES
    other_bytes = other.read_bytes()
    if case == "identical":
        victim.rename(systemd/"original-preserved")
    elif case != "healthy":
        victim.unlink()
    if case == "multiple":
        other.unlink()
    elif case == "foreign":
        victim.write_text("operator override")
    elif case == "identical":
        victim.write_bytes(original_bytes)
    elif case == "symlink":
        victim.symlink_to(other)
    elif case == "missing-parent":
        (systemd/(svc.MIGRATE+".d")/"50-dedicated-postgres.conf").unlink()
        (systemd/(svc.MIGRATE+".d")).rmdir()
    publish = svc.publish
    if case in ("race", "interrupted", "prelink"):
        def fault(path, data, receipt, receipt_path, row):
            if case == "race":
                path.write_text("racing operator")
            if case == "prelink":
                raise KeyboardInterrupt()
            publish(path, data, receipt, receipt_path, row)
            if case == "interrupted":
                # Simulate the durable intent present after link but before
                # completion was recorded.
                row["status"] = "PUBLISHING"
                tx.atomic_json(receipt_path, receipt)
                raise KeyboardInterrupt()
        monkeypatch.setattr(svc, "publish", fault)
    if case in ("interrupted", "prelink"):
        with pytest.raises(KeyboardInterrupt):
            h.repair_unit_files()
        assert h.read()["unit_repair"]["status"] == "PUBLISHING"
        monkeypatch.setattr(svc, "publish", publish)
        assert h.repair_unit_files()["status"] == "REPAIRED"
        assert h.read()["unit_repair"]["status"] == "VERIFIED"
    else:
        result = h.repair_unit_files()
        expected = ("ALREADY_INSTALLED" if case == "healthy" else
                    "REPAIRED" if case in ("missing","multiple") else "RECOVERY_REQUIRED")
        assert result["status"] == expected
        if case in ("missing","multiple"):
            assert result["files_restored"] == (2 if case == "multiple" else 1)
        elif case in ("foreign","identical","symlink","missing-parent"):
            assert not h.read()
        elif case in ("race","failed-health"):
            assert h.read()["unit_repair"]["status"] == "RECOVERY_REQUIRED"
    assert (root/".install-units.json").read_bytes() == original
    assert other.read_bytes() == other_bytes
    if case in ("missing","multiple","interrupted","prelink"):
        assert victim.read_bytes() == original_bytes
        assert h.repair_unit_files()["status"] == "ALREADY_INSTALLED"
        assert len(h.read()["unit_repair"]["files"]) == (2 if case == "multiple" else 1)
    elif case == "foreign":
        assert victim.read_text() == "operator override"
    elif case == "race":
        assert victim.read_text() == "racing operator"
    elif case == "symlink":
        assert victim.is_symlink()
    elif case == "failed-health":
        assert victim.read_bytes() == original_bytes
        h.live_install_failure = lambda **kw: None
        assert h.repair_unit_files()["status"] == "REPAIRED"


@pytest.mark.parametrize("case", ["start-api", "start-scheduler", "healthy", "failed", "job",
    "reload", "foreign-fragment", "foreign-dropin", "target-inactive", "migration-active",
    "unexpected-state", "missing-property", "dedicated", "foreign-wants",
    "inactive-dependency", "active-conflict", "failure-hook", "dependency-job", "private-tmp-absent", "private-tmp-active",
    "private-tmp-dedicated", "private-tmp-loaded-inactive", "private-tmp-job",
    "private-tmp-required", "private-tmp-masked", "private-tmp-not-enabled", "private-tmp-conflict"])
def test_runtime_repair_requires_exact_loaded_definitions_and_clean_inactive(case):
    import install_service as svc
    import subprocess
    dedicated = case in ("dedicated", "private-tmp-dedicated")
    rows = {}
    for name in svc.UNITS:
        rows[name] = {
            "LoadState":"loaded", "ActiveState":"active", "SubState":"running",
            "FragmentPath":str(svc.SYSTEMD/name), "DropInPaths":"",
            "NeedDaemonReload":"no", "Job":"", "UnitFileState":"static",
        }
        if dedicated and name != svc.TARGET:
            rows[name]["DropInPaths"] = str(svc.SYSTEMD/(name+".d/50-dedicated-postgres.conf"))
    rows[svc.TARGET].update(UnitFileState="enabled", SubState="active")
    rows[svc.MIGRATE].update(ActiveState="inactive", SubState="dead")
    unit = svc.SCHEDULER if case == "start-scheduler" else svc.API
    if case != "healthy":
        rows[unit].update(ActiveState="inactive", SubState="dead")
    if case == "failed":
        rows[unit].update(ActiveState="failed", SubState="failed")
    elif case == "job":
        rows[unit]["Job"] = "123"
    elif case == "reload":
        rows[unit]["NeedDaemonReload"] = "yes"
    elif case == "foreign-fragment":
        rows[unit]["FragmentPath"] = "/run/systemd/system/operator.service"
    elif case == "foreign-dropin":
        rows[unit]["DropInPaths"] = "/etc/systemd/system/operator.conf"
    elif case == "target-inactive":
        rows[svc.TARGET]["ActiveState"] = "inactive"
    elif case == "migration-active":
        rows[svc.MIGRATE]["ActiveState"] = "active"
    elif case == "unexpected-state":
        rows[unit]["ActiveState"] = "activating"
    elif case == "missing-property":
        del rows[unit]["Job"]
    effects = []
    deps = {"Wants":"network-online.target" + (" postgresql@16-drcontrol.service" if dedicated else ""),
            "Requires":"system.slice sysinit.target -.mount", "Requisite":"",
            "BindsTo":"", "Upholds":"", "Conflicts":"shutdown.target", "OnFailure":"", "OnSuccess":"", "PrivateTmp":"yes"}
    if case == "foreign-wants":
        deps["Wants"] += " unrelated.service"
    if case == "failure-hook":
        deps["OnFailure"] = "unrelated.service"
    if case.startswith("private-tmp-"):
        deps["Wants"] += " tmp.mount"
        if case == "private-tmp-required":
            deps["Requires"] += " tmp.mount"
        if case == "private-tmp-not-enabled":
            deps["PrivateTmp"] = "no"
        if case == "private-tmp-conflict":
            deps["Conflicts"] += " tmp.mount"
    def run(*args, timeout=30):
        if args[1] == "show":
            if any(arg.startswith("--property=Wants,") for arg in args):
                row = deps
            elif "--property=LoadState,ActiveState,Job" in args:
                assert args[-1] == "tmp.mount"
                row = {"LoadState": "not-found", "ActiveState": "inactive", "Job": ""}
                if case == "private-tmp-active":
                    row.update(LoadState="loaded", ActiveState="active")
                if case == "private-tmp-loaded-inactive":
                    row["LoadState"] = "loaded"
                if case == "private-tmp-masked":
                    row["LoadState"] = "masked"
                if case == "private-tmp-job":
                    row["Job"] = "123"
            elif "--property=ActiveState,Job" in args:
                active = "inactive" if args[-1] == "shutdown.target" else "active"
                if case == "inactive-dependency" and args[-1] == "network-online.target":
                    active = "inactive"
                if case == "active-conflict" and args[-1] == "shutdown.target":
                    active = "active"
                row = {"ActiveState":active, "Job":"123" if case == "dependency-job" else ""}
            else:
                row = rows[args[-1]]
            return subprocess.CompletedProcess(args, 0, "\n".join(
                f"{k}={v}" for k,v in row.items()), "")
        assert args[1:3] == ("start", "--job-mode=fail")
        effects.append(args[-1])
        rows[args[-1]].update(ActiveState="active", SubState="running")
        return subprocess.CompletedProcess(args, 0, "", "")
    host = svc.NativeServices(Path("/opt/datarelay-control/releases/1.0.0"), dedicated=dedicated, run=run)
    if case == "healthy":
        assert host.runtime_repair_candidates() == []
        assert not host.start_repair_unit(unit)
        assert effects == []
    elif case in ("start-api","start-scheduler","dedicated","private-tmp-absent","private-tmp-active","private-tmp-dedicated"):
        assert host.runtime_repair_candidates() == [unit]
        assert host.start_repair_unit(unit)
        assert effects == [unit]
        assert not host.start_repair_unit(unit)
    elif case in ("foreign-wants","inactive-dependency","active-conflict","failure-hook","dependency-job",
                  "private-tmp-loaded-inactive","private-tmp-job","private-tmp-required","private-tmp-masked",
                  "private-tmp-not-enabled","private-tmp-conflict"):
        assert host.runtime_repair_candidates() == [unit]
        with pytest.raises(tx.RecoveryRequired):
            host.start_repair_unit(unit)
        assert effects == []
    else:
        with pytest.raises(tx.RecoveryRequired):
            host.runtime_repair_candidates()
        assert effects == []


@pytest.mark.parametrize("case", ["healthy", "one", "both", "drift", "interrupted", "failed-health",
                                   "ambiguous-start"])
def test_host_runtime_repair_records_intent_and_never_restarts_active(tmp_path, monkeypatch, case):
    import install_host as host
    import install_service as svc
    from types import SimpleNamespace
    h = object.__new__(host.FreshHost)
    h.payload, h.receipt = tmp_path, tmp_path/".install-host.json"
    h.doc = {"version":"1.0.0", "artifact_sha256":"a"*64}
    h.plan = {"mode":"external"}
    record = {**h.doc, "plan_sha256":host.plan_digest(h.plan), "mode":"external"}
    h.save({})
    monkeypatch.setattr(host, "ROOT", tmp_path)
    monkeypatch.setattr(host.prepare.verifier, "verify_inventory", lambda path: None)
    monkeypatch.setattr(host, "_committed_install_record_locked", lambda *args, **kwargs: record)
    stopped = [] if case == "healthy" else [svc.API,svc.SCHEDULER] if case == "both" else [svc.API]
    calls = []
    h.begin = lambda: pytest.fail("fresh install replay")
    h.steps = lambda: pytest.fail("effect replay")
    def start(unit):
        assert h.read()["runtime_repair"]["status"] == "STARTING"
        assert h.read()["runtime_repair"]["unit"] == unit
        calls.append(unit)
        stopped.remove(unit)
        if case == "interrupted":
            raise KeyboardInterrupt()
        if case == "ambiguous-start":
            raise RuntimeError("connection lost after start")
        return True
    h.units = SimpleNamespace(runtime_repair_candidates=lambda:list(stopped), start_repair_unit=start)
    h.live_install_failure = lambda **kw: ("installed resources" if case == "drift" else
        "HTTPS health" if case == "failed-health" and not kw.get("allow_inactive_runtime") else None)
    if case == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            h.repair_runtime()
        assert h.read()["runtime_repair"]["status"] == "STARTING"
        assert h.repair_runtime()["status"] == "REPAIRED"
        assert calls == [svc.API]
    else:
        result = h.repair_runtime()
        assert result["status"] == ("ALREADY_INSTALLED" if case == "healthy" else
            "REPAIRED" if case in ("one","both") else "RECOVERY_REQUIRED")
        if case in ("healthy","drift"):
            assert calls == [] and not h.read()
        elif case in ("one","both"):
            assert result["units_started"] == ([svc.API,svc.SCHEDULER] if case == "both" else [svc.API])
            assert h.repair_runtime()["status"] == "ALREADY_INSTALLED"
        else:
            assert h.read()["runtime_repair"]["status"] == "RECOVERY_REQUIRED"
            h.live_install_failure = lambda **kw: None
            assert h.repair_runtime()["status"] == "REPAIRED"
            assert calls == [svc.API]


@pytest.mark.parametrize("case", ["normal","stop-failure","foreign-definition","activation-drift", "private-tmp-absent", "private-tmp-loaded-inactive"])
def test_maintenance_service_sequence_preserves_enabled_target(case):
    import install_service as svc
    import subprocess
    rows = {name: {"LoadState":"loaded","ActiveState":"active","SubState":"running",
                   "FragmentPath":str(svc.SYSTEMD/name),"DropInPaths":"",
                   "NeedDaemonReload":"no","Job":"","UnitFileState":"static"} for name in svc.UNITS}
    rows[svc.TARGET].update(UnitFileState="enabled",SubState="active")
    rows[svc.MIGRATE].update(ActiveState="inactive",SubState="dead")
    if case == "foreign-definition":
        rows[svc.API]["FragmentPath"] = "/run/systemd/system/operator.service"
    calls = []
    def run(*args,timeout=30):
        action, unit = args[1], args[-1]
        if action == "show":
            if any(x.startswith("--property=Wants,") for x in args):
                row = {"Wants":f"{svc.API} {svc.SCHEDULER} {svc.APPLY_PATH}" if unit == svc.TARGET else "network-online.target",
                       "Requires":"","Requisite":"","BindsTo":"","Upholds":"","Conflicts":"",
                       "OnFailure":"","OnSuccess":""}
                if case.startswith("private-tmp-") and unit != svc.TARGET:
                    row.update(Wants="network-online.target tmp.mount", PrivateTmp="yes")
                if case == "activation-drift" and unit == svc.TARGET:
                    row["Wants"] += " operator.service"
            elif "--property=LoadState,ActiveState,Job" in args:
                assert unit == "tmp.mount"
                row = {"LoadState":"not-found" if case=="private-tmp-absent" else "loaded",
                       "ActiveState":"inactive","Job":""}
            elif "--property=ActiveState,Job" in args:
                row = {"ActiveState":"active","Job":""}
            else:
                row = rows[unit]
            return subprocess.CompletedProcess(args,0,"\n".join(f"{k}={v}" for k,v in row.items()),"")
        calls.append((action,unit))
        assert args[2] == "--job-mode=fail"
        if action == "stop":
            if case == "stop-failure":
                return subprocess.CompletedProcess(args,1,"","failure")
            rows[unit].update(ActiveState="inactive",SubState="dead")
        elif action == "start":
            assert unit == svc.TARGET
            for name in (svc.API,svc.SCHEDULER,svc.TARGET):
                rows[name].update(ActiveState="active",SubState="active" if name==svc.TARGET else "running")
        else:
            pytest.fail("unexpected service effect")
        return subprocess.CompletedProcess(args,0,"","")
    h = svc.NativeServices(Path("/opt/datarelay-control/releases/1.0.0"),dedicated=False,run=run)
    if case in ("stop-failure","foreign-definition"):
        with pytest.raises(RuntimeError):
            h.quiesce_for_restore()
        assert calls == ([("stop",svc.SCHEDULER)] if case=="stop-failure" else [])
    else:
        assert h.quiesce_for_restore()
        assert calls == [("stop",svc.SCHEDULER),("stop",svc.API),("stop",svc.TARGET)]
        if case in ("activation-drift", "private-tmp-loaded-inactive"):
            with pytest.raises(tx.RecoveryRequired):
                h.resume_after_restore()
            assert len(calls)==3
        else:
            assert h.resume_after_restore()
            assert calls[-1] == ("start",svc.TARGET)
    assert rows[svc.TARGET]["UnitFileState"] == "enabled"

def load_operator():
    import importlib.util
    path = ROOT / "scripts/native-install/lib/operator-cli.py"
    spec = importlib.util.spec_from_file_location("native_operator_cli", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("operation,extra,expected",[
    ("history", [], 0),
    ("uninstall-plan", ["--active-bundle","active"], 0),
    ("uninstall-status", [], 0),
    ("purge-plan", [], 0),
    ("purge-status", [], 0),
    ("retained-reinstall-plan", ["--active-bundle","active"], 0),
    ("retained-reinstall-status", [], 0),
    ("status", ["--active-bundle","active"], 0),
    ("rollback-plan", ["--active-bundle","active","--target-bundle","target",
                       "--receipt","receipt.json","--external-dba"], 0),
    ("recovery-plan", ["--expected-receipt-sha256","a"*64], 0),
    ("status", ["--target-bundle","target"], 2),
    ("history", ["--active-bundle","active"], 2),
    ("recovery-plan", [], 2),
    ("recovery-plan", ["--expected-receipt-sha256","not-a-digest"], 2),
    ("restore", [], 2),
    ("uninstall", [], 2),
])
def test_operator_cli_readonly_dispatch(tmp_path,monkeypatch,capsys,operation,extra,expected):
    module=load_operator()
    monkeypatch.setattr(module.os,"geteuid",lambda:0)
    calls=[]
    def verify(path,workspace,args):
        calls.append(("verify",path.name))
        return workspace/"verified",{"version":path.name,"artifact_sha256":"a"*64},workspace,{}
    monkeypatch.setattr(module,"verify_bundle",verify)
    plan={"mode":"external"}
    monkeypatch.setattr(module.host,"original_install_plan",lambda *a:plan)
    monkeypatch.setattr(module.host,"uninstall_original_plan",lambda *a,**kw:plan)
    monkeypatch.setattr(module,"database_url",lambda *a:"fixture-secret-never-print")
    class Backend:
        def __init__(self,payload,workspace,doc,actual_plan,trust,*,database_url):
            assert actual_plan==plan and database_url=="fixture-secret-never-print"
            calls.append(("backend",doc["version"]))
        def read(self):
            return {"version":"original","artifact_sha256":"a"*64,"plan_sha256":module.host.plan_digest(plan)}
        def upgrade_version_history(self):
            calls.append(("history",))
            return {"versions":[]}
        def reinstall_admission(self,**kw):
            assert kw["candidate_doc"]["version"]=="active"
            calls.append(("status",))
            return {"status":"ALREADY_INSTALLED","changed":False}
        def retained_reinstall_status(self):
            calls.append(("retained-reinstall-status",))
            return {"status":"STAGED","activation_authorized":False}
        def plan_retained_reinstall(self,**kw):
            assert kw["active_doc"]["version"]=="active"
            calls.append(("retained-reinstall-plan",))
            return {"status":"PLANNED","execution_authorized":False}
        def plan_purge(self):
            calls.append(("purge-plan",))
            return {"status":"PLANNED"}
        def purge_status(self):
            calls.append(("purge-status",))
            return {"status":"PURGED","historical":True}
        def uninstall_status(self):
            calls.append(("uninstall-status",))
            return {"status":"UNINSTALLED","historical":True}
        def plan_uninstall(self,**kw):
            assert kw["active_doc"]["version"]=="active"
            calls.append(("uninstall-plan",))
            return {"status":"PLANNED","keep_database":True}
        def plan_rollback(self,**kw):
            assert kw["active_doc"]["version"]=="active" and kw["target_doc"]["version"]=="target"
            assert kw["receipt_name"]=="receipt.json" and kw["external_dba"]
            calls.append(("rollback-plan",))
            return {"status":"PLANNED"}
        def plan_uncertain_upgrade_recovery(self,**kw):
            assert kw=={"expected_receipt_sha256":"a"*64}
            calls.append(("recovery-plan",))
            return {"status":"PLANNED"}
    monkeypatch.setattr(module.host,"FreshHost",Backend)
    opts=[operation,"--bundle","original","--trusted-public-key","key",
          "--expected-public-key-sha256","a"*64,"--expected-publisher","fixture",*extra]
    if expected:
        with pytest.raises(SystemExit) as e:
            module.main(opts)
        assert e.value.code==expected and not calls
    else:
        assert module.main(opts)==0
        assert calls[0]==("verify","original") and calls[-1]==(operation,)
        assert "fixture-secret-never-print" not in capsys.readouterr().out


@pytest.mark.parametrize("case,code",[
    ("bad-bundle",4),("bad-active",4),("wrong-origin",6),("admission-error",6),
    ("status-recovery",6),("nonroot",3),
])
def test_operator_cli_fail_closed(tmp_path,monkeypatch,capsys,case,code):
    module=load_operator()
    monkeypatch.setattr(module.os,"geteuid",lambda:1000 if case=="nonroot" else 0)
    calls=[]
    def verify(path,workspace,args):
        calls.append(path.name)
        if case=="bad-bundle" or case=="bad-active" and path.name=="active":
            raise ValueError("secret error fixture")
        return workspace/"verified",{"version":path.name,"artifact_sha256":"a"*64},workspace,{}
    monkeypatch.setattr(module,"verify_bundle",verify)
    plan={"mode":"dedicated"}
    monkeypatch.setattr(module.host,"original_install_plan",lambda *a:plan)
    class Backend:
        def __init__(self,*a,**kw):
            calls.append("backend")
        def read(self):
            return {"version":"foreign" if case=="wrong-origin" else "original",
                    "artifact_sha256":"a"*64,"plan_sha256":module.host.plan_digest(plan)}
        def reinstall_admission(self,**kw):
            calls.append("status")
            if case=="admission-error":
                raise tx.RecoveryRequired("secret error fixture")
            return {"status":"RECOVERY_REQUIRED","changed":False}
    monkeypatch.setattr(module.host,"FreshHost",Backend)
    opts=["status","--bundle","original","--active-bundle","active","--trusted-public-key","key",
          "--expected-public-key-sha256","a"*64,"--expected-publisher","fixture"]
    if case=="status-recovery":
        assert module.main(opts)==code
    else:
        with pytest.raises(SystemExit) as e:
            module.main(opts)
        assert e.value.code==code
    if case in ("bad-bundle","bad-active","nonroot"):
        assert "backend" not in calls
    if case=="wrong-origin":
        assert "status" not in calls
    output=capsys.readouterr()
    assert "secret error fixture" not in output.err+output.out


def test_operator_external_url_file_is_private_and_not_echoed(tmp_path):
    module=load_operator()
    secret=tmp_path/"database-url"
    secret.write_text("postgresql://fixture:fixture@localhost/fixture\n")
    secret.chmod(0o600)
    assert module.database_url(secret,"external")=="postgresql://fixture:fixture@localhost/fixture"
    assert module.database_url(None,"dedicated") is None
    with pytest.raises(ValueError):
        module.database_url(secret,"dedicated")
    secret.chmod(0o644)
    with pytest.raises(ValueError):
        module.database_url(secret,"external")
    secret.chmod(0o600)
    link=tmp_path/"link"
    link.symlink_to(secret)
    with pytest.raises((ValueError,OSError)):
        module.database_url(link,"external")
    link.unlink()
    link.hardlink_to(secret)
    with pytest.raises(ValueError):
        module.database_url(secret,"external")

# Private dispatcher qualification: no actual OS, service, or DB effects.
@pytest.mark.parametrize("op,method,confirm,writers,roles,options,result,code",[
    ("install","execute","INSTALL",False,(),("plan",),0,0),
    ("recover-install","recover","RECOVER",False,(),(),5,5),
    ("backup","backup_installed",None,False,("active",),("config",),{"kind":"native_postgres_backup"},0),
    ("repair-current","repair_current","REPAIR",False,("active",),(),{"status":"REPAIRED"},0),
    ("repair-units","repair_unit_files","REPAIR",False,("active",),(),{"status":"RECOVERY_REQUIRED"},6),
    ("repair-runtime","repair_runtime","REPAIR",False,("active",),(),{"status":"ALREADY_INSTALLED"},0),
    ("upgrade-stage","prepare_upgrade","UPGRADE",False,("active","candidate"),(),{"status":"PREPARED"},0),
    ("upgrade","execute_prepared_upgrade","UPGRADE",True,("active","candidate"),("packages","external"),0,0),
    ("upgrade-reconcile","reconcile_upgrade","UPGRADE",False,("active","candidate"),("receipt_hash",),0,0),
    ("package-recover","recover_upgrade_packages","RECOVER",True,("active","candidate"),("receipt_hash",),{"status":"RECOVERED"},0),
    ("package-reconcile","recover_upgrade_packages","RECOVER",False,("active","candidate"),("receipt_hash",),{"status":"RECOVERED"},0),
    ("restore","restore_installed","RESTORE",True,("active",),("dump",),{"status":"RESTORED"},0),
    ("restore-reconcile","reconcile_restore","RESTORE",False,("active",),(),{"status":"ALREADY_RESTORED"},0),
    ("rollback","execute_rollback","ROLLBACK",True,("active","target"),("plan","receipt"),0,0),
    ("rollback-external-prepare","prepare_external_rollback","ROLLBACK",True,("active","target"),("plan","receipt"),{"status":"AWAITING_DBA"},6),
    ("rollback-external-resume","resume_external_rollback","ROLLBACK",True,("active","target"),("receipt_hash",),0,0),
    ("rollback-reconcile","reconcile_rollback","ROLLBACK",False,("active","target"),("plan",),0,0),
    ("recovery-prepare","prepare_uncertain_upgrade_recovery","RECOVER",True,("active","candidate"),("receipt_hash","plan"),{"status":"AWAITING_EXPLICIT_RESTORE"},6),
    ("recovery-restore","restore_uncertain_upgrade_database","RESTORE",True,("active","candidate"),("receipt_hash",),{"status":"AWAITING_RESOURCE_RECOVERY"},6),
    ("recovery-complete","complete_uncertain_upgrade_recovery","RECOVER",True,("active","candidate"),("receipt_hash",),{"status":"RECOVERED"},0),
    ("recovery-reconcile","reconcile_uncertain_upgrade_recovery","RECOVER",False,("active","candidate"),("receipt_hash",),{"status":"RECOVERED"},0),
    ("retention-archive","archive_retention_evidence",None,False,("active",),("receipt_hash",),{"status":"EVIDENCE_ARCHIVED"},0),
    ("retention-prune","execute_release_retention","PRUNE",False,("active",),("receipt_hash",),{"status":"RETIRED"},0),
    ("retention-reconcile","execute_release_retention","PRUNE",False,("active",),("receipt_hash",),{"status":"RETIRED"},0),
    ("uninstall","execute_uninstall","UNINSTALL",False,("active",),("plan",),{"status":"UNINSTALLED"},0),
    ("uninstall-reconcile","reconcile_uninstall","UNINSTALL",False,(),("receipt_hash",),{"status":"UNINSTALLED"},0),
    ("purge","execute_purge",None,True,(),("plan","hostname"),{"status":"PURGED"},0),
    ("purge-reconcile","reconcile_purge",None,True,(),("receipt_hash","hostname"),{"status":"PURGED"},0),
    ("archive-purge","archive_completed_purge","ARCHIVE",False,(),("receipt_hash",),{"status":"EVIDENCE_ARCHIVED"},0),
    ("retained-reinstall-stage","stage_retained_reinstall","REINSTALL",True,("active",),("plan",),{"status":"STAGED"},0),
    ("retained-reinstall-reconcile","reconcile_retained_stage","REINSTALL",True,("active",),("receipt_hash",),{"status":"STAGED"},0),
    ("retained-reinstall-activate","activate_retained_reinstall","REINSTALL",True,("active",),("receipt_hash",),{"status":"REINSTALLED"},0),
    ("retained-activation-reconcile","activate_retained_reinstall","REINSTALL",True,("active",),("receipt_hash",),{"status":"REINSTALLED"},0),
])
def test_operator_effect_contract_exact_dispatch(monkeypatch,capsys,op,method,confirm,writers,roles,options,result,code):
    import inspect
    import socket
    module=load_operator()
    monkeypatch.setattr(module.os,"geteuid",lambda:0)
    plan={"mode":"dedicated"}
    digest=module.host.plan_digest(plan)
    calls=[]
    verified={}
    def verify(path,workspace,args):
        calls.append(("verify",path.name))
        value=(workspace/"verified",{"version":path.name,"artifact_sha256":"a"*64},workspace,{"trust":path.name})
        verified[path.name]=value
        return value
    monkeypatch.setattr(module,"verify_bundle",verify)
    monkeypatch.setattr(module.host,"original_install_plan",lambda *a:plan)
    monkeypatch.setattr(module.host,"interrupted_install_plan",lambda *a:plan)
    monkeypatch.setattr(module.host,"uninstall_original_plan",lambda *a,**kw:plan)
    monkeypatch.setattr(module.install_plan,"fresh_host_plan",lambda *a,**kw:plan)
    actual_method=getattr(module.host.FreshHost,method)
    class Backend:
        def __init__(self,payload,workspace,doc,actual_plan,trust,*,database_url):
            assert (payload,doc,workspace,trust)==verified["original"]
            assert actual_plan==plan and database_url is None
        def read(self):
            return {"version":"original","artifact_sha256":"a"*64,"plan_sha256":digest}
    def call(self,*args,**kw):
        binding=inspect.signature(actual_method).bind(self,*args,**kw)
        fields=binding.arguments
        calls.append(("effect",method))
        if "active" in roles:
            prefix="candidate" if op=="backup" else "active"
            assert fields[prefix+"_doc"]==verified["active"][1]
            assert fields[prefix+"_payload"]==verified["active"][0]
        if op in ("retained-reinstall-stage","retained-reinstall-activate","retained-activation-reconcile"):
            assert fields["active_trust"]==verified["active"][3]
        if "target" in roles:
            assert fields["target_doc"]==verified["target"][1]
        if "candidate" in roles:
            assert fields["candidate_doc"]==verified["candidate"][1]
            assert fields["candidate_payload"]==verified["candidate"][0]
            if op=="upgrade-stage":
                assert fields["candidate_trust"]==verified["candidate"][3]
        if "confirm" in fields:
            assert fields["confirm"]==confirm
        if "writers_quiesced" in fields:
            assert fields["writers_quiesced"] is writers
        if "confirm_purge" in fields:
            assert fields["confirm_purge"]==socket.gethostname()
        if "expected_receipt_sha256" in fields:
            assert fields["expected_receipt_sha256"]=="b"*64
        if "expected_history_sha256" in fields:
            assert fields["expected_history_sha256"]=="b"*64
        if "expected_plan_sha256" in fields:
            assert fields["expected_plan_sha256"]==digest
        if "reconcile" in fields:
            assert fields["reconcile"] == op.endswith("-reconcile")
        if op=="upgrade":
            assert fields["allow_package_changes"] and fields["external_recovery_identity"]
        return result
    setattr(Backend,method,call)
    monkeypatch.setattr(module.host,"FreshHost",Backend)
    opts=[op,"--bundle","original","--trusted-public-key","key",
          "--expected-public-key-sha256","a"*64,"--expected-publisher","fixture"]
    if confirm:
        opts+=["--confirm",confirm]
    if writers:
        opts+=["--writers-quiesced"]
    for role in roles:
        opts+=["--"+role+"-bundle",role]
    extras={"plan":["--expected-plan-sha256",digest],"receipt_hash":["--expected-receipt-sha256","b"*64],
            "dump":["--dump","fixture.dump"],"receipt":["--receipt","fixture.json"],
            "config":["--with-config"],"packages":["--allow-package-changes"],"external":["--external-recovery-identity"],
            "hostname":["--confirm-purge",socket.gethostname()]}
    for opt in options:
        opts+=extras[opt]
    assert module._run(opts,effect_contract=True)==code
    assert calls==[("verify","original"),*[("verify",role) for role in ("active","target","candidate") if role in roles],("effect",method)]
    calls.clear()
    with pytest.raises(SystemExit) as error:
        module.main(opts)
    assert error.value.code==2 and not calls


@pytest.mark.parametrize("extra,code",[
    (["--candidate-bundle","candidate"],10),
    (["--confirm","UPGRADE","--candidate-bundle","candidate"],10),
    (["--confirm","UPGRADE","--writers-quiesced"],2),
    (["--confirm","UPGRADE","--writers-quiesced","--candidate-bundle","candidate","--dump","bad"],2),
    (["--confirm","UPGRADE","--writers-quiesced","--candidate-bundle","candidate","--target-bundle","target"],2),
])
def test_operator_effect_options_refuse_before_verification(monkeypatch,extra,code):
    module=load_operator()
    monkeypatch.setattr(module.os,"geteuid",lambda:0)
    monkeypatch.setattr(module,"verify_bundle",lambda *a:pytest.fail("unexpected verification"))
    opts=["upgrade","--bundle","original","--trusted-public-key","key",
          "--expected-public-key-sha256","a"*64,"--expected-publisher","fixture",*extra]
    with pytest.raises(SystemExit) as error:
        module._run(opts,effect_contract=True)
    assert error.value.code==code


@pytest.mark.parametrize("case",["success","committed","foreign","plan-drift","mode-drift"])
def test_interrupted_install_plan_exact_binding(tmp_path,case):
    import install_host as host
    doc={"version":"1.0.0","artifact_sha256":"a"*64}
    plan={"mode":"dedicated","packages":[]}
    state={"schema_version":1,**doc,"plan_sha256":host.plan_digest(plan),"install_plan":plan}
    journal={"schema_version":1,"operation":"install","status":"RECOVERY_REQUIRED",**doc,
             "plan_sha256":host.plan_digest(plan),"mode":"dedicated"}
    if case=="committed": journal["status"]="COMMITTED"
    if case=="foreign": journal["version"]="1.0.1"
    if case=="plan-drift": state["install_plan"]={**plan,"packages":[{}]}
    if case=="mode-drift": journal["mode"]="external"
    tx.atomic_json(tmp_path/".install-host.json",state)
    tx.atomic_json(tmp_path/".install-transaction.json",journal)
    if case=="success":
        assert host.interrupted_install_plan(tmp_path,doc)==plan
    else:
        with pytest.raises(tx.RecoveryRequired):
            host.interrupted_install_plan(tmp_path,doc)

@pytest.mark.parametrize("case",["stopped","unloaded","active","foreign","enabled","job","dropin"])
def test_uninstall_service_postconditions(case):
    import subprocess
    import install_service as svc
    def run(*args,**kw):
        unit=args[-1]
        row={"LoadState":"loaded","ActiveState":"inactive","FragmentPath":str(svc.SYSTEMD/unit),
             "DropInPaths":"","Job":"","UnitFileState":"disabled" if unit==svc.TARGET else "static"}
        if case=="unloaded":
            row.update(LoadState="not-found",FragmentPath="",UnitFileState="")
        if case=="active": row["ActiveState"]="active"
        if case=="foreign": row["FragmentPath"]="/etc/operator.service"
        if case=="enabled": row["UnitFileState"]="enabled"
        if case=="job": row["Job"]="42"
        if case=="dropin": row["DropInPaths"]="/etc/operator.conf"
        return subprocess.CompletedProcess(args,0,stdout="\n".join(k+"="+v for k,v in row.items()),stderr="")
    backend=svc.NativeServices(Path("/opt/datarelay-control/releases/1.0.0"),dedicated=False,run=run)
    assert backend.uninstall_stopped() is (case in ("stopped","unloaded"))
    assert backend.uninstall_unloaded() is (case=="unloaded")

@pytest.mark.parametrize("verified,expected",[(False,"RECOVERY_REQUIRED"),(True,"PURGED")])
def test_purge_final_verification_marker(verified,expected):
    from install_purge import Purge
    engine=Purge(None)
    plan={"cluster":None,"directories":[],"nginx_default":None,"external_dba":None}
    row={"plan":plan,"completed":["user","group"],"intent":None,"verified":verified}
    assert engine._result(row)["status"]==expected


@pytest.mark.parametrize("case",["external","protected-db","bad-endpoint"])
def test_purge_external_handoff_is_readonly(case):
    from install_purge import external_handoff
    name="fixture" if case=="external" else "postgres"
    url="postgresql://fixture:fixture-secret@example.invalid/"+name
    if case=="bad-endpoint":
        url+="?host=other.invalid"
    if case=="external":
        result=external_handoff(url)
        assert result["dba_only"] and result["database"]==name
        assert "fixture-secret" not in json.dumps(result)
    else:
        with pytest.raises(ValueError):
            external_handoff(url)


@pytest.mark.parametrize("case",["stable","changed","link","hardlink"])
def test_purge_tree_snapshot_private_fixture(tmp_path,case):
    import os
    from install_purge import tree_snapshot
    tree=tmp_path/"private-fixture"
    tree.mkdir()
    marker=tree/"marker"
    marker.write_text("fixture")
    args=({os.geteuid()},{os.getegid()})
    before=tree_snapshot(tree,*args)
    assert before==tree_snapshot(tree,*args)
    if case=="changed":
        marker.write_text("changed fixture")
        assert before!=tree_snapshot(tree,*args)
    elif case in ("link","hardlink"):
        extra=tree/"extra"
        if case=="link":
            extra.symlink_to(marker)
        else:
            extra.hardlink_to(marker)
        with pytest.raises(tx.RecoveryRequired):
            tree_snapshot(tree,*args)
    assert marker.exists()

@pytest.mark.parametrize("case",[
    "external","dedicated","wrong-host","missing-writers","stale-plan",
    "foreign-cluster","active-client","unknown-cluster-effect",
    "completed-cluster-effect","account-effect","tree-effect","final-check","external-config-drift",
    "archive","archive-stale","archive-foreign","archive-collision","archive-reappeared",
    "legacy-log","legacy-log-unsafe","legacy-log-foreign-current","ambiguous-log",
    "legacy-log-parent-drift","current-log-foreign-legacy",
    "dedicated-residue","dedicated-foreign-residue","dedicated-drift","dedicated-foreign-dropin",
    "dedicated-residue-drift","dedicated-data-remains",
])
def test_purge_state_machine_private(tmp_path,monkeypatch,case):
    """Private fixture only: every OS and database effect is a controlled adapter."""
    import os
    import socket
    import shutil
    from types import SimpleNamespace
    import install_host as host
    import install_purge as purge
    dedicated=case.startswith("dedicated-") or case in ("dedicated","foreign-cluster","active-client","unknown-cluster-effect","completed-cluster-effect")
    for name in ("ROOT","ETC","STATE","LOG","RUNTIME","PGDATA","PGCONF"):
        monkeypatch.setattr(host,name,tmp_path/name.lower())
    legacy_parent=tmp_path/"shared-log"
    legacy_parent.mkdir(mode=0o750)
    monkeypatch.setattr(host,"LEGACY_LOG",legacy_parent/"datarelay-control")
    log_path=host.LEGACY_LOG if case.startswith("legacy-log") else host.LOG
    if case=="legacy-log-unsafe":
        legacy_parent.chmod(0o775)
    for path in (host.ETC,host.STATE,log_path):
        path.mkdir()
        (path/"fixture").write_text("test-only")
    if dedicated:
        for path in (host.PGDATA,host.PGCONF):
            path.mkdir()
        dropin=host.PGCONF/"conf.d/datarelay-control.conf"
        dropin.parent.mkdir()
        dropin.write_text("signed fixture")
        dropin.chmod(0o644)
    evidence=host.uninstall_evidence_dir(host.ROOT)
    evidence.mkdir(mode=0o700)
    moved=evidence/"retained-root"
    moved.mkdir()
    payload=tmp_path/"payload"
    payload.mkdir()
    if dedicated:
        source=payload/"release/packaging/native/postgres/drcontrol.conf"
        source.parent.mkdir(parents=True)
        source.write_text("signed fixture")
        if case=="dedicated-drift":
            dropin.write_text("changed")
        if case=="dedicated-foreign-dropin":
            (dropin.parent/"foreign.conf").write_text("foreign")

    uid,gid=10001,10002
    expected={"user":{"uid":uid,"gid":gid,"home":str(host.STATE),"shell":"/usr/sbin/nologin"},"group":gid}
    observed={**expected}
    state={"account":"CREATED","service_uid":uid,"service_gid":gid,
           "directories":{str(path):{"status":"CREATED","identity":host.identity(path)}
                          for path in (host.ETC,host.STATE,log_path)}}
    if dedicated:
        state.update(cluster="BOOTSTRAPPED",pgdata_identity=host.identity(host.PGDATA),
                     pgconf_identity=host.identity(host.PGCONF))
    if case=="legacy-log-foreign-current":
        host.LOG.mkdir()
        (host.LOG/"foreign").write_text("preserve")
    if case=="current-log-foreign-legacy":
        legacy_parent.chmod(0o775)
        host.LEGACY_LOG.mkdir()
        (host.LEGACY_LOG/"foreign").write_text("preserve")
    if case=="ambiguous-log":
        host.LEGACY_LOG.mkdir()
        state["directories"][str(host.LEGACY_LOG)]={"status":"CREATED","identity":host.identity(host.LEGACY_LOG)}
    tx.atomic_json(moved/".install-host.json",state)
    original={"version":"1.0.0","artifact_sha256":"a"*64}
    uninstall={"phase":"COMPLETE","plan":{"original":original,"root_parent_identity":host.identity(host.ROOT.parent),
        "retained_config":{"identity":host.identity(host.ETC/"fixture"),
                           "sha256":host.packages.digest(host.ETC/"fixture")}}}
    tx.atomic_json(evidence/"receipt.json",uninstall)
    monkeypatch.setattr(host.prepare.verifier,"verify_inventory",lambda p:None)
    monkeypatch.setattr(purge,"account_state",lambda:{**observed})
    monkeypatch.setattr(purge,"require_idle_account",lambda *a:None)
    url="postgresql://fixture:fixture-secret@example.invalid/fixture"
    monkeypatch.setattr(host.database,"read_config",lambda *a:{"DATABASE_URL":url})
    cluster_active=dedicated
    calls=[]
    def inventory():
        return [{"port":55433,"pgdata":str(host.PGDATA),"running":True}] if cluster_active else []
    db_identity={"system_identifier":"12345678","sessions":0}
    cluster_info={"databases":["datarelay_control","postgres","template0","template1"],
                  "roles":["datarelay_control","postgres"],"tablespaces":["pg_default","pg_global"],
                  "clients":0,"prepared":0,"data_directory":str(host.PGDATA),
                  "config_file":str(host.PGCONF/"postgresql.conf"),"hba_file":str(host.PGCONF/"pg_hba.conf"),
                  "system_identifier":"12345678"}
    if case=="foreign-cluster":cluster_info["databases"].append("other")
    if case=="active-client":cluster_info["clients"]=1
    monkeypatch.setattr(host.database,"dedicated_restore_identity",lambda **kw:db_identity)
    monkeypatch.setattr(host.database,"admin_query",lambda **kw:json.dumps(cluster_info))
    def checked(*args,**kw):
        nonlocal cluster_active
        # Never invoke any subprocess or account/database command here.
        calls.append(args[0])
        if args[0]=="/usr/bin/pg_dropcluster":
            assert args[1:]==("--stop","16","drcontrol")
            if case=="unknown-cluster-effect":
                raise OSError("fixture interruption")
            if case!="dedicated-data-remains":
                host.PGDATA.rmdir()
            if case in ("dedicated-residue","dedicated-foreign-residue","dedicated-residue-drift","dedicated-data-remains"):
                if case=="dedicated-foreign-residue":
                    (host.PGCONF/"foreign").write_text("preserve")
                if case=="dedicated-residue-drift":
                    dropin.write_text("changed")
            else:
                dropin.unlink()
                dropin.parent.rmdir()
                host.PGCONF.rmdir()
            cluster_active=False
            if case=="completed-cluster-effect":
                raise OSError("fixture interruption")
        elif args[0]=="/usr/sbin/userdel":
            assert args[1:]==(host.ACCOUNT,)
            observed["user"]=None
            if case=="account-effect":
                raise OSError("fixture interruption")
        elif args[0]=="/usr/sbin/groupdel":
            assert args[1:]==(host.ACCOUNT,)
            observed["group"]=None
        else:
            pytest.fail("unexpected adapter command")
    class Backend:
        def __init__(self):
            self.payload=payload
            self.plan={"mode":"dedicated" if dedicated else "external","pg_port":55433}
            self.dedicated=dedicated
            self.config=host.ETC/"fixture"
            self.database_url=None if dedicated else url
            self.units=SimpleNamespace(uninstall_unloaded=lambda:True)
        def _uninstall_receipt(self,e):return uninstall
        def _continue_uninstall(self,e,row,*,initial):
            assert e==evidence and row==uninstall and not initial and not host.ROOT.exists()
        def cluster_state(self):return inventory()
        def checked(self,*a,**kw):return checked(*a,**kw)
    engine=purge.Purge(Backend())
    if case=="external-config-drift":
        (host.ETC/"fixture").write_text("changed retained config")
    if case in ("foreign-cluster","active-client","external-config-drift","dedicated-drift","dedicated-foreign-dropin"):
        with pytest.raises(tx.RecoveryRequired):
            engine.plan()
        assert not calls and not (evidence/purge.RECEIPT).exists()
        return
    if case in ("legacy-log-unsafe","ambiguous-log"):
        with pytest.raises((ValueError,tx.RecoveryRequired)):
            engine.plan()
        assert (log_path/"fixture").read_text()=="test-only"
        assert not calls and not (evidence/purge.RECEIPT).exists()
        if case=="legacy-log-unsafe":
            assert legacy_parent.stat().st_mode&0o777==0o775
        return
    plan=engine.plan()
    assert str(log_path) in [row["path"] for row in plan["directories"]]
    assert plan==engine.plan() and "fixture-secret" not in json.dumps(plan)
    opts={"expected_plan_sha256":plan["purge_plan_sha256"],"confirm_purge":socket.gethostname(),
          "writers_quiesced":True}
    if case=="wrong-host":opts["confirm_purge"]="wrong-host"
    if case=="missing-writers":opts["writers_quiesced"]=False
    if case=="stale-plan":(host.STATE/"late").write_text("fixture change")
    if case=="legacy-log-parent-drift":
        legacy_parent.chmod(0o775)
    if case in ("wrong-host","missing-writers","stale-plan","legacy-log-parent-drift"):
        with pytest.raises((ValueError,tx.RecoveryRequired)):
            engine.execute(**opts)
        assert not calls and not (evidence/purge.RECEIPT).exists()
        return
    if case in ("dedicated-foreign-residue","dedicated-residue-drift","dedicated-data-remains"):
        seen=[]
        with tx.observe_failures(seen.append), pytest.raises(tx.RecoveryRequired):
            engine.execute(**opts)
        assert [item["stage"] for item in seen]==["purge.cluster"]
        assert dropin.exists() and host.STATE.exists()
        if case=="dedicated-foreign-residue":
            assert (host.PGCONF/"foreign").read_text()=="preserve"
        status=engine.status()
        assert status["intent"]=="cluster" and status["status"]=="RECOVERY_REQUIRED"
        before=list(calls)
        with pytest.raises(tx.RecoveryRequired,match="uncertain effect"):
            engine.reconcile(expected_receipt_sha256=status["receipt_sha256"],
                             confirm_purge=socket.gethostname(),writers_quiesced=True)
        assert calls==before
        return
    # Real filesystem effects are restricted to the pytest temporary tree.
    if case=="tree-effect":
        original_remove=shutil.rmtree
        def interrupted(path,*,dir_fd):
            assert path==".etc-purge"
            original_remove(path,dir_fd=dir_fd)
            raise OSError("fixture interruption")
        interrupted.avoids_symlink_attacks=True
        monkeypatch.setattr(shutil,"rmtree",interrupted)
    if case=="final-check":
        original_atomic=tx.atomic_json
        def interrupted(path,row,**kw):
            if path==evidence/purge.RECEIPT and row.get("verified") is True:
                raise OSError("fixture interruption")
            return original_atomic(path,row,**kw)
        monkeypatch.setattr(tx,"atomic_json",interrupted)
    if case in ("unknown-cluster-effect","completed-cluster-effect","account-effect","tree-effect","final-check"):
        with pytest.raises(OSError,match="fixture interruption"):
            engine.execute(**opts)
        if case=="tree-effect":
            monkeypatch.setattr(shutil,"rmtree",original_remove)
        if case=="final-check":
            monkeypatch.setattr(tx,"atomic_json",original_atomic)
        status=engine.status()
        assert status["status"]=="RECOVERY_REQUIRED"
        resume={"expected_receipt_sha256":status["receipt_sha256"],"confirm_purge":socket.gethostname(),
                "writers_quiesced":True}
        if case=="unknown-cluster-effect":
            before=list(calls)
            with pytest.raises(tx.RecoveryRequired,match="uncertain effect"):
                engine.reconcile(**resume)
            assert calls==before and engine.status()==status
            return
        result=engine.reconcile(**resume)
    else:
        result=engine.execute(**opts)
    assert result["status"]=="PURGED" and result["os_packages_retained"]
    assert result["external_database_retained"] is not dedicated
    assert all(not path.exists() for path in (host.ETC,host.STATE,log_path,host.RUNTIME))
    if case=="legacy-log-foreign-current":
        assert (host.LOG/"foreign").read_text()=="preserve"
    if case=="current-log-foreign-legacy":
        assert (host.LEGACY_LOG/"foreign").read_text()=="preserve"
        assert legacy_parent.stat().st_mode&0o777==0o775
    assert observed=={"user":None,"group":None}
    assert calls.count("/usr/bin/pg_dropcluster")==int(dedicated)
    assert calls.count("/usr/sbin/userdel")==1
    assert (moved/".install-host.json").exists()
    assert engine.reconcile(expected_receipt_sha256=result["receipt_sha256"],confirm_purge=socket.gethostname(),
                            writers_quiesced=True)==result
    if case.startswith("archive"):
        digest=result["receipt_sha256"]
        archive=evidence.parent/(evidence.name+"-purged-"+digest)
        old_calls=list(calls)
        if case=="archive-foreign":
            (evidence/"foreign").write_text("fixture")
        if case=="archive-collision":
            archive.mkdir()
        if case=="archive-reappeared":
            host.ETC.mkdir()
        if case=="archive-stale":digest="0"*64
        if case!="archive":
            with pytest.raises((tx.RecoveryRequired,OSError)):
                engine.archive_completed(expected_receipt_sha256=digest,confirm="ARCHIVE")
            assert evidence.is_dir() and calls==old_calls
            return
        saved={str(p.relative_to(evidence)):p.read_bytes() for p in evidence.rglob("*") if p.is_file()}
        result=engine.archive_completed(expected_receipt_sha256=digest,confirm="ARCHIVE")
        assert result["status"]=="EVIDENCE_ARCHIVED" and result["fresh_install_requires_admission"]
        assert not evidence.exists() and archive.is_dir() and calls==old_calls
        assert {str(p.relative_to(archive)):p.read_bytes() for p in archive.rglob("*") if p.is_file()}==saved


@pytest.mark.parametrize("extra",[[],["--writers-quiesced"],["--writers-quiesced","--confirm-purge","wrong-host"]])
def test_operator_purge_confirmation_refused_before_bundle(monkeypatch,extra):
    module=load_operator()
    monkeypatch.setattr(module,"verify_bundle",lambda *a:pytest.fail("unexpected verification"))
    opts=["purge","--bundle","original","--trusted-public-key","key",
          "--expected-public-key-sha256","a"*64,"--expected-publisher","fixture",
          "--expected-plan-sha256","b"*64,*extra]
    with pytest.raises(SystemExit) as e:
        module._run(opts,effect_contract=True)
    assert e.value.code==10

@pytest.mark.parametrize("observer_fails",[False,True])
def test_scoped_failure_observation_preserves_transaction_and_redacts(tmp_path,observer_fails,capsys):
    seen=[]
    def observer(row):
        seen.append(row)
        if observer_fails:
            raise RuntimeError("private observer failure")
    steps,events=fixture_steps(tmp_path,fail="configuration",compensation_fail="release")
    with tx.observe_failures(observer):
        assert tx.execute(tmp_path,**IDENTITY,steps=steps)==6
    assert [r["stage"] for r in seen]==["apply.configuration","compensate.release"]
    for row in seen:
        assert set(row)=={"stage","error_type","sites"}
        assert row["error_type"] in ("RuntimeError","RecoveryRequired")
        assert "injected partial effect" not in json.dumps(row)
        assert "private observer failure" not in json.dumps(row)
        assert str(tmp_path) not in json.dumps(row)
        assert all(set(site)=={"file","function","line"} for site in row["sites"])
    journal=tx.read_json(tmp_path/".install-transaction.json")
    assert journal["status"]=="RECOVERY_REQUIRED"
    assert journal["phases"][2]["status"]=="RECOVERY_REQUIRED"
    tx.report_failure("lifecycle-admission",ValueError("private"))
    assert len(seen)==2
    assert capsys.readouterr()==("","")


def test_internal_observer_reports_exact_operator_refusal_without_exception_text(monkeypatch,capsys):
    module=load_operator()
    monkeypatch.setattr(module.os,"geteuid",lambda:0)
    monkeypatch.setattr(module,"verify_bundle",lambda *a: (_ for _ in ()).throw(ValueError("private url")))
    args=["status","--bundle","original","--trusted-public-key","key",
          "--expected-public-key-sha256","a"*64,"--expected-publisher","fixture"]
    seen=[]
    with module.tx.observe_failures(seen.append):
        with pytest.raises(SystemExit) as e:
            module.main(args)
    assert e.value.code==4 and len(seen)==1
    row=seen[0]
    assert row["stage"]=="bundle-verification" and row["error_type"]=="ValueError"
    assert any(x["file"]=="operator-cli.py" and x["function"]=="_run" for x in row["sites"])
    assert "private url" not in json.dumps(seen)
    assert "private url" not in capsys.readouterr().err

def test_fresh_plan_refuses_unprotected_install_parent_before_package_plan(monkeypatch,tmp_path):
    module=load_operator()
    monkeypatch.setattr(module.install_plan.os,"geteuid",lambda:0)
    monkeypatch.setattr(module.install_plan.subprocess,"run",lambda *a,**kw:None)
    observed=[]
    def refuse(path):
        observed.append(path)
        raise ValueError("unprotected canonical parent")
    monkeypatch.setattr(tx,"protected_dir",refuse)
    monkeypatch.setattr(module.install_plan.apt_plan,"plan",lambda *a,**kw:pytest.fail("package plan must not run"))
    with pytest.raises(ValueError,match="unprotected canonical parent"):
        module.install_plan.fresh_host_plan(tmp_path,tmp_path,http=18080,https=18443,
            pg=55433,server_name="_",mode="dedicated")
    assert observed==[Path("/opt")]


@pytest.mark.parametrize("target", ["/var/lib/datarelay-control-logs", "/var/log/datarelay-control"])
def test_fresh_log_namespace_refuses_existing_current_or_legacy_path(monkeypatch,tmp_path,target):
    module=load_operator()
    monkeypatch.setattr(module.install_plan.os,"geteuid",lambda:0)
    monkeypatch.setattr(module.install_plan.subprocess,"run",lambda *a,**kw:None)
    observed=[]
    monkeypatch.setattr(tx,"protected_dir",lambda p:observed.append(p) or p)
    monkeypatch.setattr(Path,"exists",lambda p:str(p)==target)
    monkeypatch.setattr(Path,"is_symlink",lambda p:False)
    monkeypatch.setattr(module.install_plan.apt_plan,"plan",lambda *a,**kw:pytest.fail("unexpected package plan"))
    with pytest.raises(ValueError,match="existing product state"):
        module.install_plan.fresh_host_plan(tmp_path,tmp_path,http=18080,https=18443,
            pg=55433,server_name="_",mode="dedicated")
    assert observed==[Path("/opt"),Path("/var/lib")]


@pytest.mark.parametrize("role", ["original", "active", "target", "candidate"])
def test_optional_runtime_profile_refused_before_host_dispatch(monkeypatch, tmp_path, role):
    module = load_operator()
    base = (tmp_path, {"version": "1.0.0", "artifact_sha256": "a"*64}, tmp_path, {})
    optional = (tmp_path, {**base[1], "runtime_profile": "mcp",
                         "runtime_profile_lock_sha256": "b"*64}, tmp_path, {})
    bundles = {key: base if key == "original" else None
               for key in ("original", "active", "target", "candidate")}
    bundles[role] = optional
    monkeypatch.setattr(module.host, "FreshHost", lambda *a, **kw: pytest.fail("host dispatch must not run"))
    monkeypatch.setattr(module.host, "original_install_plan", lambda *a, **kw: pytest.fail("host read must not run"))
    with pytest.raises(tx.RecoveryRequired, match="optional MCP"):
        module.dispatch_effect(None, **bundles)
    if role != "candidate":
        with pytest.raises(tx.RecoveryRequired, match="optional MCP"):
            module.dispatch(None, bundles["original"], bundles["active"], bundles["target"])


def test_optional_runtime_profile_plan_digest_and_host_constructor_gate(monkeypatch, tmp_path):
    module = load_operator()
    plan = {"mode": "dedicated", "requires_activation_checks": ["original"]}
    profile = {"runtime_profile": "mcp", "runtime_profile_lock_sha256": "b"*64}
    monkeypatch.setattr(module.install_plan.verifier, "runtime_profile", lambda p: {})
    assert module.install_plan.bind_runtime_profile(plan, tmp_path) is plan
    monkeypatch.setattr(module.install_plan.verifier, "runtime_profile", lambda p: profile)
    bound = module.install_plan.bind_runtime_profile(plan, tmp_path)
    assert all(bound[k] == v for k, v in profile.items())
    assert module.host.plan_digest(bound) != module.host.plan_digest(plan)
    module.install_plan.verifier.require_profile_binding(bound, profile)
    with pytest.raises(ValueError, match="profile differs"):
        module.install_plan.verifier.require_profile_binding(bound, {})
    with pytest.raises(ValueError, match="profile differs"):
        module.install_plan.verifier.require_profile_binding(bound, {**profile, "runtime_profile_lock_sha256": "c"*64})
    assert plan == {"mode": "dedicated", "requires_activation_checks": ["original"]}
    monkeypatch.setattr(module.host.os, "geteuid", lambda: 0)
    doc = {"version": "1.0.0", "artifact_sha256": "a"*64}
    for selected_doc, selected_plan in ((doc, bound), ({**doc, **profile}, plan)):
        with pytest.raises(tx.RecoveryRequired, match="optional MCP"):
            module.host.FreshHost(tmp_path, tmp_path, selected_doc, selected_plan, {})
