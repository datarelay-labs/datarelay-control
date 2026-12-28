#!/usr/bin/env python3
"""Disposable native PostgreSQL fixture: prove migration with a restricted role.

The caller starts a NEW loopback-only test cluster and supplies its private
socket directory. This program refuses a server whose actual data_directory
does not match the explicitly supplied fixture path. No existing host cluster
or operator database may be used. Two allowlisted test catalogs provide the
positive and negative extension controls.
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

import psycopg2
from psycopg2 import sql

ROOT = Path(__file__).resolve().parents[2]
ROLE = "datarelay_control"
POS = "gdc_e2e_test"
NEG = "gdc_pytest"


def provision_extension(*, host, port, user, catalog):
    # psycopg2's transaction context commits/rolls back but does not close
    # the connection. Never leave an administrator backend in a catalog
    # that restricted-role product tests subsequently reset.
    with closing(psycopg2.connect(host=host, port=port, user=user, dbname=catalog)) as conn:
        with conn:
            with conn.cursor() as cur:
                cur.execute("CREATE EXTENSION pg_stat_statements")


def require_quiet_catalog(*, host, port, user, catalog):
    # Inspect from the maintenance catalog, without terminating any session.
    with closing(psycopg2.connect(host=host, port=port, user=user, dbname="postgres")) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = %s", (catalog,))
            if cur.fetchone() != (0,):
                raise RuntimeError("private MCP fixture catalog has unexpected open connections")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--admin", required=True)
    parser.add_argument("--evidence", required=True, type=Path)
    parser.add_argument("--product-frontend", type=Path)
    a = parser.parse_args()
    if a.data.resolve().parent != a.socket.resolve().parent:
        raise SystemExit("fixture directories must share a private root")
    root = a.data.resolve().parent
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise SystemExit("fixture root must be private and owned by the invoking user")
    a.evidence.mkdir(exist_ok=False)
    conn = psycopg2.connect(host=str(a.socket), port=a.port, user=a.admin, dbname="postgres")
    conn.autocommit = True
    pw = secrets.token_urlsafe(32)
    catalogs = (NEG,) if a.product_frontend else (POS, NEG)
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW data_directory")
            if Path(cur.fetchone()[0]).resolve() != a.data.resolve():
                raise RuntimeError("not the owned fixture")
            cur.execute("SHOW server_version_num")
            version = int(cur.fetchone()[0])
            if not 160000 <= version < 170000:
                raise RuntimeError("fixture must be PostgreSQL 16")
            cur.execute("SHOW shared_preload_libraries")
            if "pg_stat_statements" not in cur.fetchone()[0]:
                raise RuntimeError("fixture must preload pg_stat_statements")
            cur.execute("SELECT datname FROM pg_database WHERE datname NOT IN ('postgres','template0','template1')")
            if cur.fetchall():
                raise RuntimeError("fixture cluster must be empty")
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (ROLE,))
            if cur.fetchone() is not None:
                raise RuntimeError("fixture role already exists")
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD %s NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS").format(sql.Identifier(ROLE)), (pw,))
            for db in catalogs:
                cur.execute(sql.SQL("CREATE DATABASE {} OWNER {} ENCODING 'UTF8' TEMPLATE template0").format(sql.Identifier(db), sql.Identifier(ROLE)))
            cur.execute("SELECT rolsuper,rolcreatedb,rolcreaterole,rolreplication,rolbypassrls FROM pg_roles WHERE rolname=%s", (ROLE,))
            flags = cur.fetchone()
            assert flags == (False,) * 5
    finally:
        conn.close()
    provision_extension(host=str(a.socket), port=a.port, user=a.admin, catalog=NEG if a.product_frontend else POS)
    # Neither the password nor database URL is passed as an argv item or written
    # to evidence. The fixture process receives it in its private environment.
    def environment(db):
        return dict(os.environ, APP_ENV="development", ENABLE_DEV_VALIDATION_LAB="false",
                   DATABASE_URL=f"postgresql+psycopg2://{ROLE}:{pw}@127.0.0.1:{a.port}/{db}",
                   PYTHONPATH=str(ROOT))
    def preflight(db, *args):
        result = subprocess.run([sys.executable, str(ROOT / "scripts/native-install/lib/postgres-preflight.py"), *args],
                                cwd=ROOT, env=environment(db), capture_output=True, text=True, timeout=20)
        return result.returncode, json.loads(result.stdout)
    def migrate(db):
        env = environment(db)
        result = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT,
                                env=env, capture_output=True, text=True, timeout=100)
        log = (result.stdout + result.stderr).replace(pw, "[redacted]")
        (a.evidence / f"{db}.log").write_text(log)
        return result.returncode, log
    if a.product_frontend:
        from mcp_product_evidence import run_product
        status, _ = migrate(NEG)
        if status != 0:
            raise RuntimeError("private MCP product migration failed")
        require_quiet_catalog(host=str(a.socket), port=a.port, user=a.admin, catalog=NEG)
        run_product(ROOT, a.evidence, a.product_frontend, environment(NEG), password=pw)
        return
    fresh_rc, fresh = preflight(POS)
    missing_rc, missing = preflight(NEG)
    assert fresh_rc == 0 and fresh["ok"] and fresh["public_table_count"] == 0
    assert missing_rc == 3 and not missing["extension_present"]
    ok_rc, _ = migrate(POS)
    fail_rc, fail_log = migrate(NEG)
    assert ok_rc == 0, "positive migration failed; see evidence"
    assert fail_rc != 0 and "pg_stat_statements" in fail_log and "permission denied" in fail_log.lower(), "negative control did not fail at extension admission"
    with psycopg2.connect(host="127.0.0.1", port=a.port, user=ROLE, password=pw, dbname=POS) as c:
        with c.cursor() as cur:
            cur.execute("SELECT version_num FROM alembic_version")
            revisions = [row[0] for row in cur.fetchall()]
            cur.execute("SELECT extname FROM pg_extension WHERE extname='pg_stat_statements'")
            assert cur.fetchone() == ("pg_stat_statements",)
            cur.execute("SELECT count(*) FROM pg_stat_statements")
            cur.fetchone()
            cur.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema='public'")
            tables = cur.fetchone()[0]
    used_rc, used = preflight(POS)
    reuse_rc, reuse = preflight(POS, "--reuse-revision", revisions[0])
    wrong_rc, wrong = preflight(POS, "--reuse-revision", "invalid-fixture-revision")
    assert used_rc == 3 and not used["ok"]
    assert reuse_rc == 0 and reuse["ok"]
    assert wrong_rc == 3 and not wrong["ok"]
    # Reuse only this newly created positive test catalog. The optional
    # schema is explicitly provisioned by its existing restricted owner,
    # never by the product migration or read-only admission.
    optional_probe = """
import json, os, sys
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import NoSuchTableError
from app.native_mcp.schema import NAMES, check_installation, provision_v1
from app.native_mcp.grant_store import grants, client_revocations, client_scope_key
engine = create_engine(os.environ['DATABASE_URL'])
catalog, role, revision = sys.argv[1:]
def check(**overrides):
    return check_installation(engine, **(dict(catalog=catalog, role=role, revision=revision) | overrides))
def refuse(**overrides):
    try:
        check(**overrides)
    except (ValueError, RuntimeError, NoSuchTableError):
        pass
    else:
        raise AssertionError('unexpected schema admission')
try:
    assert not NAMES & set(inspect(engine).get_table_names(schema='public'))
    refuse()
    assert not NAMES & set(inspect(engine).get_table_names(schema='public'))
    assert provision_v1(engine) is True
    ready = check()
    assert ready['schema_version'] == 1 and ready['revision'] == revision
    assert ready['database_oid'] > 0
    refuse(catalog='wrong-fixture')
    refuse(role='wrong-fixture')
    refuse(revision='wrong-fixture')
    # A disposable catalog only: persist a revoked grant and tombstone,
    # then reopen an independent engine. No service restart is implied.
    issuer = "https://fixture.invalid"
    resource = issuer + "/mcp"
    client = "fixture-revoked"
    key = client_scope_key(issuer, resource, client)
    grant = dict(id="00000000-0000-0000-0000-000000000001", issuer=issuer,
        resource=resource, client_id=client, subject=1, token_epoch=0, role="viewer",
        mfa_verified=False, scope="control.read", redirect_uri=issuer+"/callback",
        challenge="a"*43, expires_at=1, revoked=True, generation=7)
    tombstone = dict(key=key, issuer=issuer, resource=resource, client_id=client)
    with engine.begin() as conn:
        conn.execute(grants.insert().values(**grant))
        conn.execute(client_revocations.insert().values(**tombstone))
    from app.native_mcp.grant_fingerprint import fingerprint
    def grant_digest():
        return fingerprint(engine, catalog=catalog, role=role, revision=revision,
                           database_oid=ready['database_oid'])
    before_digest = grant_digest()
    assert len(before_digest) == 64
    engine.dispose()
    engine = create_engine(os.environ['DATABASE_URL'])
    assert provision_v1(engine) is False
    assert check() == ready
    with engine.connect() as conn:
        assert dict(conn.execute(grants.select()).mappings().one()) == grant
        assert dict(conn.execute(client_revocations.select()).mappings().one()) == tombstone
    assert grant_digest() == before_digest
    # Change a generation only in the isolated test catalog, and verify
    # that the state fingerprint detects the difference.
    with engine.begin() as conn:
        conn.execute(grants.update().where(grants.c.id == grant["id"]).values(generation=8))
    assert grant_digest() != before_digest
    print(json.dumps({'missing_refused': True, 'ready': True,
                      'wrong_identity_refused': True, 'idempotent': True,
                      'durable_revocation_preserved': True, 'grant_fingerprint_verified': True}))
finally:
    engine.dispose()
"""
    optional = subprocess.run([sys.executable, "-B", "-c", optional_probe, POS, ROLE, revisions[0]],
                              cwd=ROOT, env=environment(POS), capture_output=True, text=True, timeout=60)
    if optional.returncode:
        # The subprocess output is private; redact the fixture secret.
        (a.evidence / "optional-schema.log").write_text((optional.stdout + optional.stderr).replace(pw, "[redacted]"))
        raise RuntimeError("optional schema admission fixture failed")
    optional_report = json.loads(optional.stdout)
    assert optional_report == {"missing_refused": True, "ready": True,
                               "wrong_identity_refused": True, "idempotent": True, "durable_revocation_preserved": True, "grant_fingerprint_verified": True}
    report = {"optional_schema_admission": optional_report, "external_preflight": {"fresh": fresh, "missing_extension": missing, "nonempty": used, "reuse": reuse, "wrong_revision": wrong},
              "postgres_version_num": version, "role": ROLE, "privileged_flags": list(flags),
              "positive_full_migration": "PASS", "negative_missing_extension": "PASS",
              "alembic_revisions": revisions, "public_tables": tables,
              "pg_stat_statements_query": "PASS"}
    (a.evidence / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report))


if __name__ == "__main__":
    main()
