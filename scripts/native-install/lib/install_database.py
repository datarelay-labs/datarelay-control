"""Native fresh-install configuration, database and migration phase handlers.

Use only after signed release and fresh-host admission. The dedicated bootstrap
requires the exact newly provisioned cluster identity. External databases are
read-only admitted, never provisioned or automatically dropped by this module.
The host lifecycle owns account/directory creation, service control and rollback.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit, parse_qsl

from install_transaction import protected_dir, sync_dir

ROLE = "datarelay_control"
DATABASE = ROLE
PASSWORD = re.compile(r"[A-Za-z0-9_-]{32,128}")
SAFE_VALUE = re.compile(r"[^\x00-\x20\x7f\x22\x27\x5c]+")
ENV_NAME = "datarelay-control.env"


def bootstrap_module(release):
    path = release / "scripts/release/bootstrap_env_secrets.py"
    spec = importlib.util.spec_from_file_location("native_install_env_bootstrap", path)
    module = importlib.util.module_from_spec(spec)
    # Root-side canonical configuration import must not populate a
    # sealed release with new bytecode, including transitive imports.
    original = sys.dont_write_bytecode
    try:
        sys.dont_write_bytecode = True
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = original
    return module


def dedicated_url(port, password):
    if type(port) is not int or not 1 <= port <= 65535 or not PASSWORD.fullmatch(password):
        raise ValueError("invalid dedicated database configuration")
    return f"postgresql://{ROLE}:{password}@127.0.0.1:{port}/{DATABASE}"


def validate_url(url):
    if not isinstance(url, str) or not SAFE_VALUE.fullmatch(url):
        raise ValueError("unsupported native database URL syntax")
    parsed = urlsplit(url)
    if (parsed.scheme not in ("postgresql", "postgresql+psycopg2")
            or not parsed.hostname or not parsed.username or not parsed.password
            or not parsed.path.strip("/") or parsed.fragment):
        raise ValueError("explicit PostgreSQL host, role, password and database required")
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        raise ValueError("invalid database port")
    # Reject ambiguous URL/query combinations that could replace the explicit
    # server, role, database or session search path. Preserve ordinary TLS
    # options. Do not echo parameter values (which may contain secrets).
    allowed = {"sslmode", "sslrootcert", "sslcert", "sslkey", "sslcrl", "sslcrldir",
               "ssl_min_protocol_version", "ssl_max_protocol_version", "connect_timeout",
               "application_name", "channel_binding", "gssencmode", "target_session_attrs",
               "keepalives", "keepalives_idle", "keepalives_interval", "keepalives_count",
               "tcp_user_timeout"}
    try:
        options = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise ValueError("invalid database URL query") from None
    if len({key for key, _ in options}) != len(options) or any(key not in allowed for key, _ in options):
        raise ValueError("unsupported or ambiguous database URL query")
    return url


def create_config(release, directory, *, http, https, pg_port, database_url=None,
                  service_gid=None, seed_password=None):
    """Create one new native env using the committed canonical secret writer.

    No replacement, no shell sourcing, no credentials in argv or result.
    The final file is published only after canonical validation and fsync.
    """
    directory = protected_dir(directory)
    target = directory / ENV_NAME
    if target.exists() or target.is_symlink():
        raise FileExistsError("existing native configuration must be preserved")
    if any(type(p) is not int or not 1 <= p <= 65535 for p in (http, https, pg_port)):
        raise ValueError("invalid native port")
    module = bootstrap_module(release)
    template = release / "packaging/native/env/datarelay-control.env.template"
    values = module.parse_native_env(template.read_text(encoding="utf-8"))
    url = (dedicated_url(pg_port, secrets.token_urlsafe(48))
           if database_url is None else validate_url(database_url))
    values.update(DATABASE_URL=url, APP_ENV="production", REQUIRE_AUTH="true",
                  AUTH_DEV_HEADER_TRUST="false", GDC_DEPLOYMENT_MODE="native",
                  GDC_HTTP_PORT=str(http), GDC_HTTPS_PORT=str(https))
    if seed_password is not None:
        if not isinstance(seed_password, str) or not SAFE_VALUE.fullmatch(seed_password):
            raise ValueError("unsupported seed password syntax")
        values["GDC_SEED_ADMIN_PASSWORD"] = seed_password
    fd, name = tempfile.mkstemp(prefix=".native-env-", dir=directory)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write("".join(f"{key}={value}\n" for key, value in values.items()))
            stream.flush()
            os.fsync(stream.fileno())
        module.bootstrap_native_env(temporary, existing_install=False)
        confirmed = module.parse_native_env(temporary.read_text(encoding="utf-8"))
        if confirmed["DATABASE_URL"] != url or module.plan_native_env(confirmed, existing_install=False):
            raise ValueError("configuration bootstrap verification failed")
        if service_gid is not None:
            os.chown(temporary, os.geteuid(), service_gid)
            temporary.chmod(0o640)
        # Atomic no-replace publication; no preexisting config can be overwritten.
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        os.link(temporary, target, follow_symlinks=False)
        temporary.unlink()
        sync_dir(directory)
        return target
    finally:
        temporary.unlink(missing_ok=True)


def read_config(release, path):
    path = Path(path)
    protected_dir(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) not in (0o600, 0o640) or info.st_nlink != 1):
            raise ValueError("unprotected native configuration")
        text = stream.read(65537)
    if len(text) > 65536:
        raise ValueError("native configuration too large")
    values = bootstrap_module(release).parse_native_env(text.decode("utf-8"))
    validate_url(values.get("DATABASE_URL"))
    return values


def process(args, *, cwd, env, data=None, timeout=30):
    # Never forward stdout/stderr of database/seed commands: their errors or
    # output may contain credentials. Only controlled structural evidence leaves.
    return subprocess.run(args, cwd=cwd, env=env, input=data, text=True,
                          capture_output=True, timeout=timeout)


def clean_env():
    return {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1", "PGCONNECT_TIMEOUT": "5"}


def admin_query(*, socket_dir, port, administrator, sql, database="postgres"):
    if (not Path(socket_dir).is_absolute() or type(port) is not int
            or not 1 <= port <= 65535 or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", administrator)):
        raise ValueError("invalid dedicated cluster endpoint")
    args = (["/usr/sbin/runuser", "-u", "postgres", "--"] if os.geteuid() == 0 else [])
    if args and administrator != "postgres":
        raise ValueError("host cluster administrator must be postgres")
    result = process(args + ["/usr/bin/psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
                      "-h", str(socket_dir), "-p", str(port), "-U", administrator,
                      "-d", database], cwd="/", env=clean_env(), data=sql)
    if result.returncode:
        raise RuntimeError("dedicated cluster command failed")
    return result.stdout.strip()


def bootstrap_cluster(release, config, *, socket_dir, data_directory, port, administrator):
    """Provision only the identified fresh local cluster, not any existing DB.

    Host root invokes psql as postgres via peer authentication; private
    non-root fixtures authenticate as their own cluster owner. The host
    backend must establish that this cluster was newly created.
    """
    if os.geteuid() == 0 and (Path(data_directory).resolve() != Path("/var/lib/postgresql/16/drcontrol")
                              or Path(socket_dir).resolve() != Path("/run/postgresql")):
        raise ValueError("host bootstrap restricted to dedicated 16/drcontrol")
    values = read_config(release, config)
    parsed = urlsplit(values["DATABASE_URL"])
    if (parsed.hostname != "127.0.0.1" or parsed.port != port or parsed.username != ROLE
            or parsed.path != "/" + DATABASE or parsed.query
            or not PASSWORD.fullmatch(parsed.password or "")):
        raise ValueError("configuration is not the exact dedicated target")
    query = """SELECT json_build_object(
      'data_directory', current_setting('data_directory'),
      'port', current_setting('port')::int,
      'version', current_setting('server_version_num')::int,
      'admin', current_user,
      'superuser', (SELECT rolsuper FROM pg_roles WHERE rolname=current_user),
      'databases', (SELECT array_agg(datname ORDER BY datname) FROM pg_database),
      'role_exists', EXISTS(SELECT 1 FROM pg_roles WHERE rolname='datarelay_control'));"""
    endpoint = dict(socket_dir=socket_dir, port=port, administrator=administrator)
    identity = json.loads(admin_query(**endpoint, sql=query))
    if (Path(identity["data_directory"]).resolve() != Path(data_directory).resolve()
            or identity["port"] != port or identity["admin"] != administrator
            or identity["superuser"] is not True or not 160000 <= identity["version"] < 170000
            or identity["databases"] != ["postgres", "template0", "template1"]
            or identity["role_exists"] is not False):
        raise ValueError("dedicated cluster identity or fresh-state mismatch")
    sql = (release / "packaging/native/postgres/bootstrap.sql").read_text(encoding="utf-8")
    # URL-safe generated password only, bound as a psql variable via stdin.
    admin_query(**endpoint, sql="\\set app_password '" + parsed.password + "'\n" + sql)
    query = """SELECT json_build_object(
       'owner', pg_get_userbyid(datdba),
       'encoding', pg_encoding_to_char(encoding),
       'restricted', NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls),
       'login', rolcanlogin,
       'extension', EXISTS(SELECT 1 FROM pg_extension WHERE extname='pg_stat_statements'))
       FROM pg_database JOIN pg_roles ON rolname='datarelay_control'
       WHERE datname=current_database();"""
    check = json.loads(admin_query(**endpoint, database=DATABASE, sql=query))
    if check != {"owner": ROLE, "encoding": "UTF8", "restricted": True,
                 "login": True, "extension": True}:
        raise RuntimeError("dedicated database postcondition failed")
    return check


def app_command(release, config, args, *, timeout=180, data=None, expected_values=None):
    values = read_config(release, config)
    if expected_values is not None and values != expected_values:
        raise ValueError("native command configuration changed")
    env = {**clean_env(), **values, "HOME": str(release)}
    # Do not allow configuration to override the unit-owned runtime settings
    # or to inject Python/loader environment variables into lifecycle commands.
    for name in env:
        if name.startswith(("PYTHON", "LD_", "PG")) and name not in (
                "PYTHONDONTWRITEBYTECODE", "PGCONNECT_TIMEOUT"):
            raise ValueError("unsafe lifecycle environment key")
    python = release / "venv/bin/python"
    command = [str(python), "-B", *args]
    if os.geteuid() == 0:
        command = ["/usr/sbin/runuser", "-u", "datarelay-control", "--", *command]
    if data is not None:
        return process(command, cwd=release, env=env, data=data, timeout=timeout)
    return process(command, cwd=release, env=env, timeout=timeout)


def admit_database(release, config):
    script = release / "native-install/lib/postgres-preflight.py"
    result = app_command(release, config, [str(script)], timeout=30)
    if result.returncode:
        raise ValueError("database admission failed")
    report = json.loads(result.stdout)
    if (report.get("ok") is not True or report.get("public_table_count") != 0
            or report.get("extension_present") is not True
            or report.get("public_other_object_count") != 0
            or report.get("schema_usage") is not True
            or report.get("schema_create") is not True
            or report.get("server_in_recovery") is not False
            or report.get("encoding") != "UTF8"):
        raise ValueError("fresh database admission not confirmed")
    return report


def migration_check(release, config, *, fresh):
    args = ["-m", "app.db.validate_migrations", "--json"]
    if fresh:
        args.append("--pre-upgrade")
    result = app_command(release, config, args)
    report = json.loads(result.stdout)
    heads = report.get("repo_heads")
    if (report.get("ok") is not True or report.get("errors") != []
            or not isinstance(heads, list) or len(heads) != 1):
        raise RuntimeError("migration graph or admission invalid")
    if fresh:
        if (result.returncode != 2 or report.get("exit_code") != 2
                or report.get("db_revision") is not None):
            raise RuntimeError("fresh migration admission failed")
    else:
        if (result.returncode not in (0, 3) or report.get("db_revision_is_head") is not True
                or report.get("exit_code") != result.returncode
                or report.get("db_revision") != heads[0]):
            raise RuntimeError("migration head verification failed")
    # Return only non-secret revision facts, never command output.
    return {"exit_code": result.returncode, "repo_heads": report["repo_heads"],
            "db_revision_is_head": report["db_revision_is_head"]}


def migrate_fresh(release, config, *, run_migrate_unit):
    """Execute the canonical explicit migration unit and verify actual head.

    The host adapter supplies systemd activation; fixture tests execute the
    same unit commands directly, without claiming systemd qualification.
    """
    admit_database(release, config)
    before = migration_check(release, config, fresh=True)
    if run_migrate_unit() is not True:
        raise RuntimeError("explicit migration unit failed")
    after = migration_check(release, config, fresh=False)
    if before["repo_heads"] != after["repo_heads"]:
        raise RuntimeError("candidate migration graph changed")
    return after


def compatible_revision(release, config, revision):
    """Validate exact archive revision against the sealed local graph, offline."""
    if not isinstance(revision, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", revision):
        raise ValueError("invalid archive revision")
    code = (
        "import json,sys; from app.db.migration_integrity import load_script_directory; "
        "s=load_script_directory(); r=s.get_revision(sys.argv[1]); "
        "print(json.dumps({'revision':r.revision,'heads':s.get_heads()}))"
    )
    result = app_command(release, config, ["-c", code, revision])
    if result.returncode:
        raise RuntimeError("archive revision not in candidate graph")
    row = json.loads(result.stdout)
    if row.get("revision") != revision or len(row.get("heads", [])) != 1:
        raise RuntimeError("archive revision or candidate graph differs")
    return row["heads"][0]


def pre_upgrade_existing(release, config, revision):
    """Read-only canonical graph and existing DB revision admission."""
    expected = compatible_revision(release, config, revision)
    result = app_command(release, config,
                         ["-m", "app.db.validate_migrations", "--json", "--pre-upgrade"])
    row = json.loads(result.stdout)
    if (result.returncode not in (0, 3) or row.get("exit_code") != result.returncode
            or row.get("ok") is not True or row.get("errors") != []
            or row.get("db_revision") != revision or row.get("repo_heads") != [expected]
            or row.get("db_revision_in_repo") is not True):
        raise RuntimeError("existing revision migration admission failed")
    return expected


def migrate_restored(release, config, revision, *, run_migrate_unit):
    """Use canonical existing-revision pre-upgrade, never fresh admission."""
    expected = pre_upgrade_existing(release, config, revision)
    if run_migrate_unit() is not True:
        raise RuntimeError("restored migration unit failed")
    after = migration_check(release, config, fresh=False)
    if after["repo_heads"] != [expected]:
        raise RuntimeError("restored migration head differs")
    return after


def dedicated_restore_identity(*, socket_dir, data_directory, port, administrator):
    """Read-only exact local cluster/database identity for confirmed restore."""
    if os.geteuid() == 0 and (Path(data_directory).resolve() != Path("/var/lib/postgresql/16/drcontrol")
                              or Path(socket_dir).resolve() != Path("/run/postgresql")):
        raise ValueError("host restore restricted to dedicated 16/drcontrol")
    result = json.loads(admin_query(socket_dir=socket_dir, port=port, administrator=administrator,
        sql="""SELECT json_build_object(
           'data_directory', current_setting('data_directory'),
           'port', current_setting('port')::int,
           'version', current_setting('server_version_num')::int,
           'system_identifier', (SELECT system_identifier::text FROM pg_control_system()),
           'primary', NOT pg_is_in_recovery(),
           'database_oid', d.oid::int8, 'owner', pg_get_userbyid(d.datdba),
           'encoding', pg_encoding_to_char(d.encoding),
           'sessions', (SELECT count(*) FROM pg_stat_activity WHERE datid=d.oid),
           'restricted', NOT (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls),
           'login', r.rolcanlogin, 'allows_connections', d.datallowconn)
           FROM pg_database d JOIN pg_roles r ON r.rolname='datarelay_control'
           WHERE d.datname='datarelay_control';"""))
    if (not isinstance(result, dict) or result.get("data_directory") != str(data_directory)
            or result.get("port") != port or not 160000 <= result.get("version", 0) < 170000
            or result.get("primary") is not True or result.get("owner") != ROLE
            or result.get("encoding") != "UTF8" or result.get("restricted") is not True
            or result.get("login") is not True or result.get("allows_connections") is not True
            or type(result.get("database_oid")) is not int or result["database_oid"] <= 0
            or not re.fullmatch(r"[0-9]+", result.get("system_identifier", ""))):
        raise RuntimeError("dedicated restore identity differs")
    return result


def recreate_dedicated_database(*, socket_dir, data_directory, port, administrator,
                                expected, confirm):
    """Explicit destructive boundary; caller must hold lock, quiesce and back up.

    Refuse any active connections, use non-FORCE DROP so racing connections
    fail closed. No other database, role, cluster or service is modified.
    A partial recreation is not replayed automatically.
    """
    if confirm != "RESTORE":
        raise ValueError("explicit RESTORE confirmation required")
    endpoint = dict(socket_dir=socket_dir, port=port, administrator=administrator)
    before = dedicated_restore_identity(data_directory=data_directory, **endpoint)
    if before != expected or before["sessions"] != 0:
        raise RuntimeError("dedicated restore target changed or has connections")
    # Recheck immutable identity and absence of sessions inside the same psql
    # connection as the DROP. The psql conditional is not shell interpolation.
    # All interpolated values here are validated integers.
    sql = rf"""SELECT (d.oid={before['database_oid']} AND
       (SELECT system_identifier FROM pg_control_system())={int(before['system_identifier'])}
       AND pg_get_userbyid(d.datdba)='datarelay_control'
       AND NOT EXISTS(SELECT 1 FROM pg_stat_activity WHERE datid=d.oid)) AS admitted
       FROM pg_database d WHERE datname='datarelay_control' \gset
\if :admitted
DROP DATABASE datarelay_control;
CREATE DATABASE datarelay_control OWNER datarelay_control ENCODING 'UTF8' TEMPLATE template0;
\else
SELECT 1/0;
\endif
"""
    admin_query(**endpoint, sql=sql)
    admin_query(**endpoint, database=DATABASE, sql="CREATE EXTENSION pg_stat_statements;")
    after = dedicated_restore_identity(data_directory=data_directory, **endpoint)
    if (after["system_identifier"] != before["system_identifier"]
            or after["database_oid"] == before["database_oid"] or after["sessions"] != 0):
        raise RuntimeError("dedicated recreation not confirmed")
    return after
