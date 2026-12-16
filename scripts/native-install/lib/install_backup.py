"""Native backup, receipt and archive-restore primitives.

Only the lifecycle adapter admits a real installation. No service or
cluster administration here. Archives contain secrets; hashes are
integrity evidence, not encryption or proof of a successful restore.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tarfile
import tempfile
from urllib.parse import unquote, urlsplit, urlunsplit

import install_database as database
import install_transaction as tx

DUMP = re.compile(r"gdc-postgres-[0-9]{8}T[0-9]{6}Z\.dump")
REVISION = re.compile(r"[A-Za-z0-9_]{1,64}")
PG_RESTORE = "/usr/lib/postgresql/16/bin/pg_restore"


def connection_env(url):
    """Preserve admitted TLS/endpoint options; password never enters argv."""
    parsed = urlsplit(database.validate_url(url))
    # Split at the final @, retaining original percent-encoded username
    # and IPv6 authority. Never reconstruct the host from decoded text.
    userinfo, host = parsed.netloc.rsplit("@", 1)
    username, _ = userinfo.split(":", 1)
    password = unquote(parsed.password, errors="strict")
    if not password or "\x00" in password:
        raise ValueError("unsupported PostgreSQL password")
    sanitized = urlunsplit(("postgresql", username + "@" + host,
                            parsed.path, parsed.query, ""))
    return {**database.clean_env(), "PATH": "/usr/lib/postgresql/16/bin:/usr/bin:/bin",
            "HOME": "/nonexistent",
            "PGPASSFILE": "/dev/null", "PGPASSWORD": password,
            "DATABASE_URL": sanitized}


@contextmanager
def private_directory(path, expected=None):
    path = tx.protected_dir(path)
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        identity = dict(device=st.st_dev, inode=st.st_ino, uid=st.st_uid,
                        gid=st.st_gid, mode=stat.S_IMODE(st.st_mode))
        if identity["uid"] != os.geteuid() or identity["mode"] != 0o700:
            raise tx.RecoveryRequired("backup directory must be private")
        if expected is not None and identity != expected:
            raise tx.RecoveryRequired("backup directory identity changed")
        yield fd
        observed = path.lstat()
        if (observed.st_dev, observed.st_ino) != (st.st_dev, st.st_ino):
            raise tx.RecoveryRequired("backup directory replaced")
    finally:
        os.close(fd)


@contextmanager
def artifact(directory, name):
    if not isinstance(name, str) or Path(name).name != name or name in ("", ".", ".."):
        raise ValueError("invalid backup artifact name")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(stream.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or
                stat.S_IMODE(st.st_mode) != 0o600 or st.st_nlink != 1 or not st.st_size):
            raise tx.RecoveryRequired("untrusted backup artifact")
        yield stream


def fingerprint(directory, name):
    with artifact(directory, name) as stream:
        size = os.fstat(stream.fileno()).st_size
        sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
        if os.fstat(stream.fileno()).st_size != size:
            raise tx.RecoveryRequired("backup changed while reading")
        return {"name": name, "bytes": size, "sha256": sha256}


def small_file(directory, name, limit=65536):
    with artifact(directory, name) as stream:
        body = stream.read(limit + 1)
    if len(body) > limit:
        raise tx.RecoveryRequired("oversized backup metadata")
    return body


def put(directory, name, body):
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as stream:
        stream.write(body)
        stream.flush()
        os.fsync(stream.fileno())


def command(args, *, env, pass_fds=(), timeout=3600, data=None):
    # Kill the process group on timeout, including pg_dump launched by
    # the canonical shell helper. Never propagate raw DB diagnostics.
    import signal
    with subprocess.Popen(args, env=env, pass_fds=pass_fds,
                          stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as proc:
        try:
            out, _ = proc.communicate(data, timeout=timeout)
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            raise
        if proc.returncode:
            raise tx.RecoveryRequired("PostgreSQL backup/archive command failed")
        return out


def archive_list(stream):
    fd = stream.fileno()
    stream.seek(0)
    result = command([PG_RESTORE, "--list", "/proc/self/fd/" + str(fd)],
                     env=database.clean_env(), pass_fds=(fd,), timeout=180)
    if not result or len(result) > 16 * 1024 * 1024:
        raise tx.RecoveryRequired("invalid archive inventory")
    return result


def restore_list(body):
    """Keep the exact TOC except the pre-created required extension."""
    result = []
    for line in body.splitlines(keepends=True):
        if re.match(rb"^[0-9]+; [0-9]+ [0-9]+ (?:EXTENSION - pg_stat_statements|COMMENT - EXTENSION pg_stat_statements)(?:[ \t]|\r?$)", line.rstrip(b"\n")):
            continue
        result.append(line)
    if not any(re.match(rb"^[0-9]+;", line) for line in result):
        raise tx.RecoveryRequired("archive has no restorable objects")
    return b"".join(result)


def verify_dump(directory, name, *, allow_empty=False):
    if not DUMP.fullmatch(name):
        raise ValueError("native custom dump required")
    info = fingerprint(directory, name)
    sidecar = small_file(directory, name + ".sha256", 512)
    if sidecar != f"{info['sha256']}  {name}\n".encode():
        raise tx.RecoveryRequired("backup digest sidecar mismatch")
    with artifact(directory, name) as stream:
        if stream.read(5) != b"PGDMP":
            raise tx.RecoveryRequired("not a PostgreSQL custom archive")
        toc = archive_list(stream)
        if not allow_empty:
            restore_list(toc)
    return info


CONFIG_MEMBERS = frozenset({"etc/datarelay-control/datarelay-control.env",
    "var/lib/datarelay-control/tls/server.crt", "var/lib/datarelay-control/tls/server.key"})


def config_tar(directory, name, config_files):
    # Caller supplies only canonical, already identity-verified bytes,
    # not arbitrary paths. Archive members are regular files, no links.
    if set(config_files) != CONFIG_MEMBERS:
        raise ValueError("invalid native configuration inventory")
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                 0o600, dir_fd=directory)
    with os.fdopen(fd, "wb") as stream:
        with tarfile.open(fileobj=stream, mode="w") as tar:
            for path, body in sorted(config_files.items()):
                if not isinstance(body, bytes) or not 0 < len(body) <= 1048576:
                    raise ValueError("invalid native configuration artifact")
                entry = tarfile.TarInfo(path)
                entry.size, entry.mode = len(body), 0o600
                tar.addfile(entry, io.BytesIO(body))
        stream.flush()
        os.fsync(stream.fileno())


def read_config_tar(directory, name, expected):
    """Read fixed configuration bytes, never extract paths or follow links."""
    with artifact(directory, name) as stream:
        if os.fstat(stream.fileno()).st_size > 4 * 1024 * 1024:
            raise tx.RecoveryRequired("oversized configuration archive")
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected["sha256"]:
            raise tx.RecoveryRequired("configuration archive digest differs")
        stream.seek(0)
        result = {}
        with tarfile.open(fileobj=stream, mode="r:") as tar:
            for member in tar:
                if (member.name not in CONFIG_MEMBERS or member.name in result
                        or not member.isfile() or member.mode != 0o600
                        or not 0 < member.size <= 1048576):
                    raise tx.RecoveryRequired("unexpected configuration archive member")
                source = tar.extractfile(member)
                if source is None:
                    raise tx.RecoveryRequired("configuration archive member missing")
                with source:
                    body = source.read(member.size + 1)
                if len(body) != member.size:
                    raise tx.RecoveryRequired("configuration archive member truncated")
                result[member.name] = body
        if set(result) != CONFIG_MEMBERS:
            raise tx.RecoveryRequired("configuration archive inventory incomplete")
        return result


def create_backup(release, backups, *, url, version, artifact_sha256, mode,
                  revision, expected_directory=None, config_files=None, revalidate=lambda: True):
    """Use canonical pg_dump helper in a private same-filesystem stage.

    Only receipt-last complete sets are admitted for native restore.
    Incomplete publication is retained, never overwritten or accepted.
    """
    tx.validate_identity(version, artifact_sha256, mode, "0"*64)
    if revision is not None and not REVISION.fullmatch(revision):
        raise ValueError("invalid migration revision")
    env = connection_env(url)
    if revision is None:
        require_empty_target(env)
    with private_directory(backups, expected_directory) as directory:
        with tempfile.TemporaryDirectory(prefix=".native-backup-", dir=f"/proc/self/fd/{directory}") as staging:
            stage = os.open(staging, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                command(["/bin/bash", str(release / "scripts/ops/backup-postgres.sh")],
                        env={**env, "BACKUP_DIR":f"/proc/self/fd/{stage}"},
                        pass_fds=(stage,))
                names = os.listdir(stage)
                dumps = [name for name in names if DUMP.fullmatch(name)]
                if len(dumps) != 1 or set(names) != {dumps[0], dumps[0]+".sha256"}:
                    raise tx.RecoveryRequired("unexpected canonical backup output")
                name = dumps[0]
                dump = verify_dump(stage, name, allow_empty=revision is None)
                receipt = {"schema_version":1, "kind":"native_postgres_backup",
                           "version":version, "artifact_sha256":artifact_sha256,
                           "mode":mode, "revision":revision, "dump":dump, "config":None}
                files = [name, name+".sha256"]
                if config_files is not None:
                    cfg = name.removesuffix(".dump")+".config.tar"
                    config_tar(stage, cfg, config_files)
                    receipt["config"] = fingerprint(stage, cfg)
                    files.append(cfg)
                if revision is None:
                    require_empty_target(env)
                if revalidate() is not True:
                    raise tx.RecoveryRequired("backup source changed during capture")
                receipt_name = name+".native.json"
                put(stage, receipt_name, (json.dumps(receipt, sort_keys=True, indent=2)+"\n").encode())
                # Preflight all names. Atomic link also refuses a racing
                # creation; no replacement and receipt always last.
                for item in [*files, receipt_name]:
                    try:
                        os.stat(item, dir_fd=directory, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    raise tx.RecoveryRequired("backup artifact already exists")
                for item in [*files, receipt_name]:
                    with artifact(stage, item) as stream:
                        os.fsync(stream.fileno())
                    os.link(item, item, src_dir_fd=stage, dst_dir_fd=directory, follow_symlinks=False)
                    os.unlink(item, dir_fd=stage)
                    os.fsync(directory)
                    os.fsync(stage)
                return receipt
            finally:
                os.close(stage)


def verify_backup(directory, name, *, mode=None):
    """Caller holds a pinned protected backup directory descriptor."""
    if not DUMP.fullmatch(name):
        raise ValueError("native custom dump required")
    receipt = json.loads(small_file(directory, name+".native.json"))
    if (not isinstance(receipt, dict)
            or set(receipt) != {"schema_version","kind","version","artifact_sha256","mode","revision","dump","config"}
            or receipt.get("schema_version") != 1
            or receipt.get("kind") != "native_postgres_backup"
            or (mode is not None and receipt.get("mode") != mode)
            or (receipt.get("revision") is not None and
                not REVISION.fullmatch(receipt["revision"]))):
        raise tx.RecoveryRequired("native backup receipt invalid")
    tx.validate_identity(receipt["version"], receipt["artifact_sha256"], receipt["mode"], "0"*64)
    if receipt.get("dump") != verify_dump(directory, name, allow_empty=receipt["revision"] is None):
        raise tx.RecoveryRequired("native backup receipt digest differs")
    cfg = receipt.get("config")
    if cfg is not None:
        expected = name.removesuffix(".dump")+".config.tar"
        if cfg != fingerprint(directory, expected):
            raise tx.RecoveryRequired("configuration archive digest differs")
        read_config_tar(directory, expected, cfg)
    return receipt


def readonly_query(env, sql):
    """Query the same explicit libpq connection used by pg_restore."""
    result = command(["/usr/lib/postgresql/16/bin/psql", "-X", "-w", "-qAt",
                      "-v", "ON_ERROR_STOP=1", "--dbname="+env["DATABASE_URL"]],
                     env={**env, "PGOPTIONS":"-c default_transaction_read_only=on -c statement_timeout=10000"},
                     timeout=30, data=sql.encode())
    return json.loads(result)


def target_identity(env):
    parsed = urlsplit(env["DATABASE_URL"])
    return {"database": unquote(parsed.path.lstrip("/"), errors="strict"),
            "role": unquote(parsed.username, errors="strict")}


def external_rollback_identity(url):
    """Read-only DBA handoff identity; never grant privileges or alter objects."""
    env=connection_env(url)
    observed=readonly_query(env, """SELECT json_build_object(
        'database', current_database(), 'role', current_user,
        'database_oid', (SELECT oid::int8 FROM pg_database WHERE datname=current_database()),
        'system_identifier', (SELECT system_identifier::text FROM pg_control_system()),
        'server_address', inet_server_addr()::text, 'port', inet_server_port(),
        'version', current_setting('server_version_num')::int,
        'primary', NOT pg_is_in_recovery());""")
    if (not isinstance(observed,dict) or any(observed.get(k)!=v for k,v in target_identity(env).items())
            or not valid_external_rollback_identity(observed)):
        raise tx.RecoveryRequired("external rollback database identity unavailable or differs")
    return observed


def valid_external_rollback_identity(value):
    return (isinstance(value,dict) and set(value)=={"database","role","database_oid","system_identifier",
        "server_address","port","version","primary"}
        and all(isinstance(value[k],str) and value[k] for k in ("database","role","server_address"))
        and type(value["database_oid"]) is int and value["database_oid"]>0
        and isinstance(value["system_identifier"],str) and re.fullmatch(r"[0-9]+",value["system_identifier"]) is not None
        and type(value["port"]) is int and 1<=value["port"]<=65535
        and type(value["version"]) is int and 160000<=value["version"]<170000
        and value["primary"] is True)


def require_empty_target(env):
    # Check user schemas and objects, excluding only members of the
    # required extension. No DROP or cleanup is ever attempted here.
    result = readonly_query(env, """WITH RECURSIVE extension_objects(classid, objid) AS (
      SELECT d.classid, d.objid FROM pg_depend d JOIN pg_extension e ON e.oid=d.refobjid
      WHERE d.objsubid=0 AND d.refclassid='pg_extension'::regclass
        AND d.deptype='e' AND e.extname='pg_stat_statements'
      UNION
      SELECT d.classid, d.objid FROM pg_depend d JOIN extension_objects x
      ON d.refclassid=x.classid AND d.refobjid=x.objid
      WHERE d.objsubid=0 AND d.refobjsubid=0 AND d.deptype='i'
    ) SELECT json_build_object(
      'database', current_database(), 'role', current_user,
      'version', current_setting('server_version_num')::int,
      'primary', NOT pg_is_in_recovery(), 'encoding', current_setting('server_encoding'),
      'usage', has_schema_privilege(current_user,'public','USAGE'),
      'create', has_schema_privilege(current_user,'public','CREATE'),
      'extensions', (SELECT array_agg(extname ORDER BY extname) FROM pg_extension),
      'other_schemas', (SELECT count(*) FROM pg_namespace
           WHERE nspname NOT IN ('public','information_schema') AND left(nspname,3) <> 'pg_'),
      'objects', (SELECT count(*) FROM (
          SELECT 'pg_class'::regclass AS classid, c.oid FROM pg_class c WHERE relnamespace='public'::regnamespace
          UNION ALL SELECT 'pg_proc'::regclass, oid FROM pg_proc WHERE pronamespace='public'::regnamespace
          UNION ALL SELECT 'pg_type'::regclass, oid FROM pg_type WHERE typnamespace='public'::regnamespace
          UNION ALL SELECT 'pg_collation'::regclass, oid FROM pg_collation WHERE collnamespace='public'::regnamespace
          UNION ALL SELECT 'pg_conversion'::regclass, oid FROM pg_conversion WHERE connamespace='public'::regnamespace
          UNION ALL SELECT 'pg_operator'::regclass, oid FROM pg_operator WHERE oprnamespace='public'::regnamespace
          UNION ALL SELECT 'pg_opclass'::regclass, oid FROM pg_opclass WHERE opcnamespace='public'::regnamespace
          UNION ALL SELECT 'pg_opfamily'::regclass, oid FROM pg_opfamily WHERE opfnamespace='public'::regnamespace
          UNION ALL SELECT 'pg_ts_config'::regclass, oid FROM pg_ts_config WHERE cfgnamespace='public'::regnamespace
          UNION ALL SELECT 'pg_ts_dict'::regclass, oid FROM pg_ts_dict WHERE dictnamespace='public'::regnamespace
          UNION ALL SELECT 'pg_ts_parser'::regclass, oid FROM pg_ts_parser WHERE prsnamespace='public'::regnamespace
          UNION ALL SELECT 'pg_ts_template'::regclass, oid FROM pg_ts_template WHERE tmplnamespace='public'::regnamespace
      ) objects WHERE NOT EXISTS (
          SELECT 1 FROM extension_objects x WHERE x.classid=objects.classid
          AND x.objid=objects.oid)),
      'global_objects', (SELECT count(*) FROM pg_event_trigger) +
                        (SELECT count(*) FROM pg_publication) +
                        (SELECT count(*) FROM pg_foreign_data_wrapper) +
                        (SELECT count(*) FROM pg_foreign_server) +
                        (SELECT count(*) FROM pg_largeobject_metadata)
    );""")
    expected = target_identity(env)
    if (any(result.get(k) != v for k,v in expected.items())
            or not 160000 <= result.get("version",0) < 170000
            or result.get("primary") is not True or result.get("encoding") != "UTF8"
            or result.get("usage") is not True or result.get("create") is not True
            or result.get("extensions") != ["pg_stat_statements","plpgsql"]
            or any(result.get(k) != 0 for k in ("other_schemas","objects","global_objects"))):
        raise tx.RecoveryRequired("restore target is not admitted empty")
    return expected


def verify_restored_revision(env, revision):
    observed = readonly_query(env, """SELECT json_build_object(
       'database', current_database(), 'role', current_user,
       'revisions', (SELECT array_agg(version_num ORDER BY version_num) FROM public.alembic_version));""")
    if (any(observed.get(k) != v for k,v in target_identity(env).items())
            or observed.get("revisions") != [revision]):
        raise tx.RecoveryRequired("restored database revision not confirmed")


def restore_empty_archive(directory, name, *, url, mode, expected_receipt, confirm):
    """Internal restore primitive for an explicitly admitted EMPTY target.

    No drop/create, cleanup, service orchestration or public CLI. The
    lifecycle caller must perform pre-restore backup and quiescence.
    PostgreSQL restores all selected entries in a single transaction.
    """
    if confirm != "RESTORE":
        raise ValueError("explicit RESTORE confirmation required")
    receipt = verify_backup(directory, name, mode=mode)
    if receipt != expected_receipt or receipt["revision"] is None:
        raise tx.RecoveryRequired("restore receipt identity changed or empty safety backup")
    env = connection_env(url)
    with artifact(directory, name) as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != receipt["dump"]["sha256"]:
            raise tx.RecoveryRequired("archive changed before restore")
        toc = restore_list(archive_list(stream))
        require_empty_target(env)
        stream.seek(0)
        with tempfile.TemporaryFile(mode="w+b") as listing:
            listing.write(toc)
            listing.flush()
            listing.seek(0)
            fd, lf = stream.fileno(), listing.fileno()
            command([PG_RESTORE, "--no-owner", "--no-privileges", "--exit-on-error",
                     "--single-transaction", "--no-password",
                     "--dbname="+env["DATABASE_URL"], "--use-list=/proc/self/fd/"+str(lf),
                     "/proc/self/fd/"+str(fd)], env=env, pass_fds=(fd,lf))
    verify_restored_revision(env, receipt["revision"])
    return receipt


def require_no_other_sessions(url):
    env = connection_env(url)
    row = readonly_query(env, """SELECT json_build_object(
       'database', current_database(), 'role', current_user,
       'sessions', (SELECT count(*) FROM pg_stat_activity
                    WHERE datname=current_database() AND pid<>pg_backend_pid()));""")
    if (any(row.get(k) != v for k,v in target_identity(env).items()) or row.get("sessions") != 0):
        raise tx.RecoveryRequired("database writers not quiescent")
    return True
