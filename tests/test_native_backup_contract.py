"""Native backup/restore contracts; real PostgreSQL is opt-in and isolated."""
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
import tempfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/native-install/lib"))
import install_backup as backup
import install_transaction as tx

URL = "postgresql://fixture:fixture%40password@127.0.0.1:55439/fixture?sslmode=require"
STAMP = "gdc-postgres-20261216T000000Z.dump"
CONFIG = {"etc/datarelay-control/datarelay-control.env": b"fixture=secret",
          "var/lib/datarelay-control/tls/server.crt": b"fixture cert",
          "var/lib/datarelay-control/tls/server.key": b"fixture key"}
TOC = (b"; Archive\n2; 3079 16385 EXTENSION - pg_stat_statements \n"
       b"3; 0 0 COMMENT - EXTENSION pg_stat_statements \n"
       b"4; 1259 16386 TABLE public fixture fixture\n"
       b"5; 0 16386 TABLE DATA public fixture fixture\n")


def test_connection_environment_preserves_tls_without_password_in_uri():
    env = backup.connection_env(URL)
    assert env["PGPASSWORD"] == "fixture@password"
    assert env["DATABASE_URL"] == "postgresql://fixture@127.0.0.1:55439/fixture?sslmode=require"
    assert env["PGPASSFILE"] == "/dev/null"
    with pytest.raises(ValueError):
        backup.connection_env(URL + "&host=elsewhere")


def test_toc_filters_only_required_extension():
    assert backup.restore_list(TOC) == (b"; Archive\n4; 1259 16386 TABLE public fixture fixture\n"
                                       b"5; 0 16386 TABLE DATA public fixture fixture\n")
    with pytest.raises(tx.RecoveryRequired):
        backup.restore_list(b"; no data\n")


def fake_backup(monkeypatch, *, fail=False):
    def command(args, *, env, pass_fds=(), **kw):
        if args[0] == "/bin/bash":
            assert "fixture@password" not in str(args)
            assert env["PGPASSWORD"] == "fixture@password"
            assert "password" not in env["DATABASE_URL"]
            stage = Path(env["BACKUP_DIR"])
            path = stage/STAMP
            path.write_bytes(b"PGDMPfixture")
            path.chmod(0o600)
            if fail:
                raise tx.RecoveryRequired("simulated failure")
            sidecar = stage/(STAMP+".sha256")
            sidecar.write_text(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {STAMP}\n")
            sidecar.chmod(0o600)
            return b""
        assert args[0] == backup.PG_RESTORE
        assert "--list" in args
        return TOC
    monkeypatch.setattr(backup, "command", command)


def create(folder, **kw):
    return backup.create_backup(ROOT, folder, url=URL, version="1.0.0",
        artifact_sha256="a"*64, mode="external", revision="fixture_revision", **kw)


@pytest.mark.parametrize("case", ["success", "config", "corrupt", "foreign", "collision",
                                  "failed", "source-drift", "sidecar", "receipt", "config-tar"])
def test_backup_receipt_last_and_fail_closed(tmp_path, monkeypatch, case):
    folder = tmp_path/"backups"
    folder.mkdir(mode=0o700)
    fake_backup(monkeypatch, fail=case=="failed")
    if case == "collision":
        (folder/STAMP).write_text("operator")
    if case in ("collision","failed","source-drift"):
        with pytest.raises(tx.RecoveryRequired):
            create(folder, revalidate=lambda:case!="source-drift")
        assert not (folder/(STAMP+".native.json")).exists()
        if case == "collision":
            assert (folder/STAMP).read_text() == "operator"
        else:
            assert not list(folder.iterdir())
        return
    result = create(folder, config_files=CONFIG if case in ("config","config-tar") else None)
    with backup.private_directory(folder) as directory:
        assert backup.verify_backup(directory, STAMP, mode="external") == result
        assert "fixture@password" not in json.dumps(result)
        if case == "config":
            with tarfile.open(folder/result["config"]["name"]) as tar:
                assert {m.name for m in tar.getmembers()} == set(CONFIG)
                assert all(m.isfile() and m.mode==0o600 for m in tar.getmembers())
                assert tar.extractfile("etc/datarelay-control/datarelay-control.env").read() == CONFIG["etc/datarelay-control/datarelay-control.env"]
        elif case == "corrupt":
            (folder/STAMP).write_bytes(b"PGDMPtampered")
        elif case == "foreign":
            (folder/STAMP).rename(folder/"original")
            (folder/STAMP).symlink_to(folder/"original")
        elif case == "sidecar":
            (folder/(STAMP+".sha256")).write_text("bad")
        elif case == "receipt":
            (folder/(STAMP+".native.json")).unlink()
        elif case == "config-tar":
            cfg = result["config"]["name"]
            # Even a matching digest cannot admit a traversal member.
            with tarfile.open(folder/cfg,"w") as tar:
                info = tarfile.TarInfo("../operator")
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tar.addfile(info)
            result["config"] = backup.fingerprint(directory,cfg)
            (folder/(STAMP+".native.json")).write_text(json.dumps(result))
        if case in ("corrupt","foreign","sidecar","receipt","config-tar"):
            with pytest.raises((OSError, tx.RecoveryRequired)):
                backup.verify_backup(directory, STAMP)


@pytest.fixture
def private_restore_socket():
    # Linux sockaddr_un permits at most 107 bytes including the socket name.
    # Hosted RUNNER_TEMP + pytest basetemp + test name can exceed that limit.
    # Only the socket is relocated; data and logs remain in the owned fixture.
    with tempfile.TemporaryDirectory(prefix="drc-restore-sock-", dir="/tmp") as directory:
        yield Path(directory)


def test_private_restore_socket_is_short_and_owned(private_restore_socket):
    sock = private_restore_socket
    assert len(os.fsencode(sock / ".s.PGSQL.65535")) <= 107
    assert sock.stat().st_uid == os.geteuid()
    assert sock.stat().st_mode & 0o777 == 0o700


def test_real_postgres_backup_and_empty_restore(tmp_path, monkeypatch, private_restore_socket):
    pgroot = os.environ.get("NATIVE_TEST_PG16_ROOT")
    if not pgroot:
        pytest.skip("isolated PostgreSQL 16 fixture not supplied")
    assert os.geteuid() != 0
    pgroot = Path(pgroot)
    bin = pgroot/"usr/lib/postgresql/16/bin"
    data = tmp_path/"data"
    sock = private_restore_socket
    backups = tmp_path/"backups"
    backups.mkdir(mode=0o700)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1",0))
        port = probe.getsockname()[1]
    def run(args, **kw):
        return subprocess.run([str(x) for x in args], check=True, capture_output=True,
                              timeout=20, **kw).stdout
    run([bin/"initdb", "-D", data, "-L", pgroot/"usr/share/postgresql/16",
         "-U", "fixture_admin", "--no-locale", "--encoding=UTF8",
         "--auth-local=trust", "--auth-host=scram-sha-256"])
    def admin(db, sql):
        return run(["/usr/lib/postgresql/16/bin/psql","-X","-w","-qAt",
                    "-h",sock,"-p",str(port),"-U","fixture_admin","-d",db,
                    "-v","ON_ERROR_STOP=1"],input=sql.encode()).decode().strip()
    try:
        run([bin/"pg_ctl","-D",data,"-l",tmp_path/"server.log","-o",
             f"-c listen_addresses=127.0.0.1 -c unix_socket_directories={sock} -c unix_socket_permissions=0700 -p {port}",
             "-w","-t","10","start"])
        admin("postgres", "CREATE ROLE fixture LOGIN PASSWORD 'fixture@password';")
        # Dedicated recreation is exercised only in the newly initialized,
        # nonroot, private SCRAM fixture above. No host cluster is used.
        admin("postgres", "CREATE ROLE datarelay_control LOGIN PASSWORD 'fixture@password';")
        admin("postgres", "CREATE DATABASE datarelay_control OWNER datarelay_control;")
        admin("datarelay_control", "CREATE EXTENSION pg_stat_statements; SET ROLE datarelay_control; CREATE TABLE public.alembic_version(version_num text); INSERT INTO public.alembic_version VALUES ('fixture_revision'); CREATE TABLE public.old_probe(v text); INSERT INTO public.old_probe VALUES ('before');")
        for db in ("source_db","target_db","race_target","empty_safety"):
            admin("postgres", f"CREATE DATABASE {db} OWNER fixture;")
            admin(db, "CREATE EXTENSION pg_stat_statements;")
        admin("postgres", "CREATE DATABASE restricted_target OWNER fixture_admin;")
        admin("restricted_target", "CREATE EXTENSION pg_stat_statements; GRANT USAGE,CREATE ON SCHEMA public TO fixture;")
        admin("source_db", """SET ROLE fixture;
          CREATE SCHEMA extra;
          CREATE TABLE extra.marker(v text);
          INSERT INTO extra.marker VALUES ('extra-data');
          CREATE TABLE public.alembic_version(version_num text NOT NULL);
          INSERT INTO public.alembic_version VALUES ('fixture_revision');
          CREATE TABLE public.probe(v text NOT NULL);
          INSERT INTO public.probe VALUES ('preserved-data');""")
        url = f"postgresql://fixture:fixture%40password@127.0.0.1:{port}/source_db?sslmode=disable"
        target = url.replace("/source_db?", "/target_db?")
        result = backup.create_backup(ROOT, backups, url=url, version="1.0.0",
            artifact_sha256="a"*64, mode="external", revision="fixture_revision", config_files=CONFIG)
        name = result["dump"]["name"]
        def empty():
            return admin("target_db", "SELECT count(*) FROM pg_tables WHERE schemaname='public';") == "0"
        with backup.private_directory(backups) as directory:
            args = dict(url=target, mode="external", expected_receipt=result)
            with pytest.raises(ValueError, match="confirmation"):
                backup.restore_empty_archive(directory,name,confirm="",**args)
            assert empty()
            # Real mid-restore permission failure: the restricted role
            # can create public objects but cannot create the extra schema.
            with pytest.raises(tx.RecoveryRequired,match="command failed"):
                backup.restore_empty_archive(directory,name,confirm="RESTORE",
                    **{**args,"url":url.replace("/source_db?","/restricted_target?")})
            assert admin("restricted_target","SELECT count(*) FROM pg_tables WHERE schemaname='public';") == "0"
            assert admin("restricted_target","SELECT count(*) FROM pg_namespace WHERE nspname='extra';") == "0"
            # Inject a conflicting writer after the real empty admission.
            # Earlier restore DDL must roll back; the writer's data survives.
            admit = backup.require_empty_target
            def conflicting_writer(env):
                result = admit(env)
                admin("race_target", "SET ROLE fixture; CREATE TABLE public.probe(v text); INSERT INTO public.probe VALUES ('operator-data');")
                return result
            with monkeypatch.context() as patch:
                patch.setattr(backup,"require_empty_target",conflicting_writer)
                with pytest.raises(tx.RecoveryRequired,match="command failed"):
                    backup.restore_empty_archive(directory,name,confirm="RESTORE",
                        **{**args,"url":url.replace("/source_db?","/race_target?")})
            assert admin("race_target","SELECT v FROM public.probe;") == "operator-data"
            assert admin("race_target","SELECT count(*) FROM pg_namespace WHERE nspname='extra';") == "0"
            assert admin("race_target","SELECT to_regclass('public.alembic_version') IS NULL;") == "t"
            # A non-table user schema object is not an empty restore target.
            admin("target_db","SET ROLE fixture; CREATE FUNCTION public.operator_probe() RETURNS int LANGUAGE sql AS 'SELECT 1';")
            with pytest.raises(tx.RecoveryRequired,match="not admitted empty"):
                backup.restore_empty_archive(directory,name,confirm="RESTORE",**args)
            assert admin("target_db","SELECT public.operator_probe();") == "1"
            admin("target_db","SET ROLE fixture; DROP FUNCTION public.operator_probe();")
            assert backup.restore_empty_archive(directory,name,confirm="RESTORE",**args) == result
            assert admin("target_db","SELECT v FROM public.probe;") == "preserved-data"
            assert admin("target_db","SELECT v FROM extra.marker;") == "extra-data"
            assert admin("target_db","SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid='public.probe'::regclass;") == "fixture"
            with pytest.raises(tx.RecoveryRequired,match="not admitted empty"):
                backup.restore_empty_archive(directory,name,confirm="RESTORE",**args)
            assert admin("target_db","SELECT count(*) FROM public.probe;") == "1"
            assert admin("source_db","SELECT count(*) FROM public.probe;") == "1"
        empty_dir = tmp_path/"empty_backup"
        empty_dir.mkdir(mode=0o700)
        empty_url = url.replace("/source_db?","/empty_safety?")
        assert backup.require_no_other_sessions(empty_url)
        blank = backup.create_backup(ROOT,empty_dir,url=empty_url,version="1.0.0",
                     artifact_sha256="a"*64,mode="external",revision=None)
        with backup.private_directory(empty_dir) as directory:
            assert backup.verify_backup(directory,blank["dump"]["name"]) == blank
            with pytest.raises(tx.RecoveryRequired,match="empty safety backup"):
                backup.restore_empty_archive(directory,blank["dump"]["name"],url=empty_url,mode="external",
                                             expected_receipt=blank,confirm="RESTORE")
        assert admin("empty_safety","SELECT count(*) FROM pg_tables WHERE schemaname='public';") == "0"
        import install_database as db
        endpoint = dict(socket_dir=sock,data_directory=data,port=port,administrator="fixture_admin")
        before = db.dedicated_restore_identity(**endpoint)
        dedicated_url = f"postgresql://datarelay_control:fixture%40password@127.0.0.1:{port}/datarelay_control?sslmode=disable"
        dedicated_dir = tmp_path/"dedicated_backup"
        dedicated_dir.mkdir(mode=0o700)
        safety = backup.create_backup(ROOT,dedicated_dir,url=dedicated_url,version="1.0.0",
                  artifact_sha256="a"*64,mode="dedicated",revision="fixture_revision")
        with pytest.raises(ValueError,match="confirmation"):
            db.recreate_dedicated_database(**endpoint,expected=before,confirm="")
        with pytest.raises(RuntimeError,match="target changed"):
            db.recreate_dedicated_database(**endpoint,expected={**before,"database_oid":1},confirm="RESTORE")
        assert admin("datarelay_control","SELECT v FROM public.old_probe;") == "before"
        after = db.recreate_dedicated_database(**endpoint,expected=before,confirm="RESTORE")
        assert after["database_oid"] != before["database_oid"]
        assert after["system_identifier"] == before["system_identifier"]
        with backup.private_directory(dedicated_dir) as directory:
            backup.restore_empty_archive(directory,safety["dump"]["name"],url=dedicated_url,mode="dedicated",
                                         expected_receipt=safety,confirm="RESTORE")
        assert admin("datarelay_control","SELECT v FROM public.old_probe;") == "before"
        assert admin("source_db","SELECT v FROM public.probe;") == "preserved-data"
    finally:
        if (data/"postmaster.pid").exists():
            run([bin/"pg_ctl","-D",data,"-m","fast","-w","-t","10","stop"])


@pytest.mark.parametrize("case", ["healthy", "identity-drift", "health-drift", "capture-drift"])
def test_installed_backup_admission_holds_lock_and_preserves_source(tmp_path, monkeypatch, case):
    import install_host as host
    root, state = tmp_path/"journal", tmp_path/"state"
    root.mkdir()
    state.mkdir()
    folder = state/"backups"
    folder.mkdir(mode=0o700)
    h = object.__new__(host.FreshHost)
    h.payload, h.release = root, ROOT
    h.config = tmp_path/"config"
    h.config.write_text("fixture-preserved")
    h.plan = {"mode":"external"}
    h.doc = {"version":"1.0.0","artifact_sha256":"a"*64}
    record = {**h.doc,"mode":"external","plan_sha256":host.plan_digest(h.plan)}
    if case == "identity-drift":
        record["artifact_sha256"] = "b"*64
    monkeypatch.setattr(host,"ROOT",root)
    monkeypatch.setattr(host,"STATE",state)
    monkeypatch.setattr(host.prepare.verifier,"verify_inventory",lambda path:None)
    monkeypatch.setattr(host,"_committed_install_record_locked",lambda *args:record)
    monkeypatch.setattr(host.database,"read_config",lambda *args:{"DATABASE_URL":URL})
    monkeypatch.setattr(host.database,"migration_check",lambda *args,**kw:{"repo_heads":["fixture_revision"]})
    h.verify_directory = lambda path:host.identity(path)
    h.backup_config_snapshot = lambda:CONFIG
    checks = []
    def live():
        checks.append(1)
        if case == "health-drift" or case == "capture-drift" and len(checks)>1:
            return "HTTPS health"
    h.live_install_failure = live
    fake_backup(monkeypatch)
    original = backup.create_backup
    def locked(*args,**kw):
        with pytest.raises(tx.RecoveryRequired,match="another lifecycle"):
            with tx.exclusive(root):
                pass
        return original(*args,**kw)
    monkeypatch.setattr(backup,"create_backup",locked)
    if case == "healthy":
        result = h.backup_installed(with_config=True)
        assert result["revision"] == "fixture_revision"
        assert result["config"] is not None
        assert (folder/(STAMP+".native.json")).is_file()
    else:
        with pytest.raises(tx.RecoveryRequired):
            h.backup_installed(with_config=True)
        assert not list(folder.iterdir())
    assert h.config.read_text() == "fixture-preserved"


@pytest.mark.parametrize("case", ["success", "confirmation", "foreign-source", "nonempty",
    "quiescence-failure", "backup-failure", "restore-failure", "migration-failure",
    "activation-failure", "health-failure", "interrupted"])
def test_external_restore_lifecycle_keeps_durable_phase_without_replay(tmp_path, monkeypatch, case):
    import install_host as host
    from types import SimpleNamespace
    root, state = tmp_path/"journal", tmp_path/"state"
    root.mkdir()
    state.mkdir()
    folder = state/"backups"
    folder.mkdir(mode=0o700)
    h = object.__new__(host.FreshHost)
    h.payload, h.release, h.receipt = root, ROOT, root/".install-host.json"
    h.config = tmp_path/"env"
    h.config.write_text("unchanged")
    h.dedicated = False
    h.plan = {"mode":"external"}
    h.doc = {"version":"1.0.0","artifact_sha256":"a"*64}
    record = {**h.doc,"mode":"external","plan_sha256":host.plan_digest(h.plan)}
    source = {"version":"1.0.0","artifact_sha256":"a"*64,"mode":"external",
              "revision":"old_revision","dump":{"name":STAMP},"config":None}
    if case == "foreign-source":
        source["artifact_sha256"] = "b"*64
    safety = {**source,"revision":None,"dump":{"name":"safety.dump"}}
    h.save({})
    monkeypatch.setattr(host,"ROOT",root)
    monkeypatch.setattr(host,"STATE",state)
    monkeypatch.setattr(host.prepare.verifier,"verify_inventory",lambda path:None)
    def committed(*args,**kw):
        row = h.read().get("restore")
        if row and row["status"] != "VERIFIED" and not kw.get("allow_restore"):
            raise tx.RecoveryRequired("restore requires reconciliation")
        return record
    monkeypatch.setattr(host,"_committed_install_record_locked",committed)
    monkeypatch.setattr(host.database,"read_config",lambda *args:{"DATABASE_URL":URL})
    monkeypatch.setattr(host.database,"compatible_revision",lambda *args:"new_revision")
    monkeypatch.setattr(host.database,"migration_check",lambda *args,**kw:{"repo_heads":["new_revision"]})
    h.verify_directory = lambda path:host.identity(path)
    h.backup_config_snapshot = lambda:CONFIG
    h.restore_static_admission = lambda:None
    h.live_install_failure = lambda:"HTTPS health" if case == "health-failure" else None
    calls = []
    stopped = False
    def quiesce():
        nonlocal stopped
        assert h.read()["restore"]["phase"] == "QUIESCING"
        calls.append("quiesce")
        stopped = case != "quiescence-failure"
        return stopped
    def resume():
        nonlocal stopped
        assert h.read()["restore"]["phase"] == "ACTIVATING"
        calls.append("activate")
        if case == "interrupted":
            stopped = False
            raise KeyboardInterrupt()
        if case == "activation-failure":
            return False
        stopped = False
        return True
    h.units = SimpleNamespace(quiesce_for_restore=quiesce,
        maintenance_stopped=lambda:stopped, resume_after_restore=resume,
        start_migrate_unit=lambda:True)
    def empty(env):
        if case == "nonempty":
            raise tx.RecoveryRequired("not empty")
    monkeypatch.setattr(backup,"require_empty_target",empty)
    monkeypatch.setattr(backup,"require_no_other_sessions",lambda url:True)
    monkeypatch.setattr(backup,"verify_backup",lambda d,name,**kw:source if name==STAMP else safety)
    def capture(*args,**kw):
        assert stopped and h.read()["restore"]["phase"] == "BACKING_UP"
        assert kw["revision"] is None and kw["config_files"] == CONFIG
        calls.append("backup")
        if case == "backup-failure":
            raise tx.RecoveryRequired("backup failed")
        assert kw["revalidate"]() is True
        return safety
    monkeypatch.setattr(backup,"create_backup",capture)
    def restore(*args,**kw):
        assert stopped and h.read()["restore"]["phase"] == "RESTORING"
        assert h.read()["restore"]["pre_restore"] == safety
        calls.append("restore")
        if case == "restore-failure":
            raise tx.RecoveryRequired("archive restore failed")
    monkeypatch.setattr(backup,"restore_empty_archive",restore)
    def migrate(*args,**kw):
        assert stopped and h.read()["restore"]["phase"] == "MIGRATING"
        calls.append("migrate")
        if case == "migration-failure":
            raise RuntimeError("migration failed")
        return {"repo_heads":["new_revision"]}
    monkeypatch.setattr(host.database,"migrate_restored",migrate)
    monkeypatch.setattr(host.database,"recreate_dedicated_database",
                        lambda **kw:pytest.fail("external DB recreation forbidden"))
    if case in ("confirmation","foreign-source","nonempty"):
        with pytest.raises((ValueError,tx.RecoveryRequired)):
            h.restore_installed(STAMP,confirm="" if case=="confirmation" else "RESTORE",writers_quiesced=True)
        assert calls == [] and not h.read()
    elif case == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            h.restore_installed(STAMP,confirm="RESTORE",writers_quiesced=True)
        assert h.read()["restore"]["phase"] == "ACTIVATING"
        assert h.reconcile_restore(confirm="RESTORE")["status"] == "RESTORED"
        assert calls == ["quiesce","backup","restore","migrate","activate"]
    else:
        result = h.restore_installed(STAMP,confirm="RESTORE",writers_quiesced=True)
        if case == "success":
            assert result["status"] == "RESTORED"
            assert h.read()["restore"]["status"] == "VERIFIED"
            assert calls == ["quiesce","backup","restore","migrate","activate"]
        else:
            phase = {"quiescence-failure":"QUIESCING","backup-failure":"BACKING_UP",
                     "restore-failure":"RESTORING","migration-failure":"MIGRATING",
                     "activation-failure":"ACTIVATING","health-failure":"VERIFYING"}[case]
            assert result["status"] == "RECOVERY_REQUIRED"
            assert h.read()["restore"]["phase"] == phase
            previous = list(calls)
            with pytest.raises(tx.RecoveryRequired,match="reconciliation"):
                h.restore_installed(STAMP,confirm="RESTORE",writers_quiesced=True)
            assert calls == previous
            if phase not in ("ACTIVATING","VERIFYING"):
                with pytest.raises(tx.RecoveryRequired,match="operator recovery"):
                    h.reconcile_restore(confirm="RESTORE")
    assert h.config.read_text() == "unchanged"


def test_existing_revision_migration_preserves_canonical_contract(monkeypatch,tmp_path):
    import install_database as db
    import subprocess
    calls = []
    def command(release,config,args,**kw):
        calls.append(args)
        if args[0] == "-c":
            report = {"revision":"old","heads":["head"]}
            code = 0
        elif "--pre-upgrade" in args:
            report = {"exit_code":3,"ok":True,"errors":[],"db_revision":"old",
                      "repo_heads":["head"],"db_revision_in_repo":True}
            code = 3
        else:
            report = {"exit_code":0,"ok":True,"errors":[],"db_revision":"head",
                      "repo_heads":["head"],"db_revision_is_head":True}
            code = 0
        return subprocess.CompletedProcess(args,code,json.dumps(report),"")
    monkeypatch.setattr(db,"app_command",command)
    assert db.migrate_restored(tmp_path,tmp_path/"env","old",run_migrate_unit=lambda:True)["repo_heads"] == ["head"]
    assert calls[1] == ["-m","app.db.validate_migrations","--json","--pre-upgrade"]
    with pytest.raises(RuntimeError,match="migration unit failed"):
        db.migrate_restored(tmp_path,tmp_path/"env","old",run_migrate_unit=lambda:False)


@pytest.mark.parametrize("case", ["success", "database", "role", "oid", "cluster",
                                  "address", "port", "version", "replica", "permission"])
def test_external_rollback_identity_query(monkeypatch, case):
    observed = {"database": "fixture", "role": "fixture", "database_oid": 100,
                "system_identifier": "12345", "server_address": "127.0.0.1",
                "port": 55439, "version": 160016, "primary": True}
    invalid = {"database": ("database", "other"), "role": ("role", "other"),
               "oid": ("database_oid", 0), "cluster": ("system_identifier", "unknown"),
               "address": ("server_address", None), "port": ("port", 0),
               "version": ("version", 150000), "replica": ("primary", False)}
    if case in invalid:
        key, value = invalid[case]
        observed[key] = value
    calls = []
    def command(args, *, env, timeout, data):
        calls.append(args)
        assert args[0].endswith("/psql")
        assert "--dbname=" + env["DATABASE_URL"] in args
        assert env["PGOPTIONS"] == "-c default_transaction_read_only=on -c statement_timeout=10000"
        assert env["DATABASE_URL"] == "postgresql://fixture@127.0.0.1:55439/fixture?sslmode=require"
        assert timeout == 30
        assert data.lstrip().startswith(b"SELECT json_build_object(")
        for term in (b"current_database()", b"current_user", b"pg_database",
                     b"pg_control_system()", b"inet_server_addr()", b"inet_server_port()",
                     b"server_version_num", b"pg_is_in_recovery()"):
            assert term in data
        if case == "permission":
            raise tx.RecoveryRequired("fixture identity unavailable")
        return json.dumps(observed).encode()
    monkeypatch.setattr(backup, "command", command)
    if case == "success":
        assert backup.external_rollback_identity(URL) == observed
    else:
        with pytest.raises(tx.RecoveryRequired):
            backup.external_rollback_identity(URL)
    assert len(calls) == 1
