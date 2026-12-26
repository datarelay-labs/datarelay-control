#!/usr/bin/env python3
"""Read-only PostgreSQL admission for an explicitly configured external server.

DATABASE_URL is supplied through the protected runtime environment, not argv.
No role, extension, schema, configuration, or service is modified.
"""
import argparse
import json
import os
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool


def inspect(connection, *, expected_revision=None):
    version = int(connection.execute(text("SHOW server_version_num")).scalar_one())
    role = connection.execute(text(
        "SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname=current_user"
    )).one()
    extension = bool(connection.execute(text(
        "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname='pg_stat_statements')"
    )).scalar_one())
    table_count = int(connection.execute(text(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind IN ('r','p','f')"
    )).scalar_one())
    capabilities = connection.execute(text(
        "SELECT has_schema_privilege(current_user, 'public', 'USAGE'), "
        "has_schema_privilege(current_user, 'public', 'CREATE'), "
        "pg_is_in_recovery(), current_setting('server_encoding')"
    )).one()
    other_objects = int(connection.execute(text(
        "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
        "WHERE n.nspname='public' AND c.relkind IN ('v','m','S','c') "
        "AND NOT EXISTS (SELECT 1 FROM pg_depend d JOIN pg_extension e ON e.oid=d.refobjid "
        "WHERE d.classid='pg_class'::regclass AND d.objid=c.oid AND d.objsubid=0 "
        "AND d.refclassid='pg_extension'::regclass AND d.deptype='e' "
        "AND e.extname='pg_stat_statements')"
    )).scalar_one())
    errors = []
    warnings = []
    revisions = []
    if not 160000 <= version < 170000:
        errors.append("PostgreSQL 16.x required")
    if not capabilities[0] or not capabilities[1]:
        errors.append("Application role requires USAGE and CREATE on public schema")
    if capabilities[2]:
        errors.append("Writable primary PostgreSQL required")
    if capabilities[3] != "UTF8":
        errors.append("UTF8 database required")
    if role[0]:
        warnings.append("External database role is a superuser; use a restricted application role")
    if not extension:
        errors.append("DBA must run CREATE EXTENSION IF NOT EXISTS pg_stat_statements in the target database")
    if expected_revision is None:
        if table_count or other_objects:
            errors.append("Fresh installation requires an empty public schema")
    else:
        has_revision = bool(connection.execute(text(
            "SELECT to_regclass('public.alembic_version') IS NOT NULL"
        )).scalar_one())
        if has_revision:
            revisions = list(connection.execute(text("SELECT version_num FROM public.alembic_version")).scalars())
        if revisions != [expected_revision]:
            errors.append("Existing database revision does not match the requested reuse revision")
    return {"server_version_num": version, "role_superuser": bool(role[0]),
            "role_createdb": bool(role[1]), "role_createrole": bool(role[2]),
            "extension_present": extension, "public_table_count": table_count,
            "public_other_object_count": other_objects,
            "schema_usage": bool(capabilities[0]), "schema_create": bool(capabilities[1]),
            "server_in_recovery": bool(capabilities[2]), "encoding": capabilities[3],
            "revisions": revisions, "warnings": warnings, "errors": errors, "ok": not errors}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--reuse-revision", help="Expected exact Alembic revision for existing database reuse")
    args = p.parse_args()
    url = os.environ.get("DATABASE_URL")
    if not url:
        p.exit(3, "DATABASE_URL must be provided through the environment\n")
    engine = None
    try:
        from sqlalchemy.engine import make_url
        parsed = make_url(url)
        if parsed.drivername not in ("postgresql", "postgresql+psycopg2"):
            p.exit(3, "PostgreSQL URL required\n")
        engine = create_engine(parsed, poolclass=NullPool,
                               connect_args={"connect_timeout": 5, "options": "-c default_transaction_read_only=on -c statement_timeout=10000"})
        with engine.connect() as connection:
            result = inspect(connection, expected_revision=args.reuse_revision)
        print(json.dumps(result))
        return 0 if result["ok"] else 3
    except Exception as exc:
        # Do not display exception text or connection URLs; they may contain secrets.
        print(json.dumps({"ok": False, "error": type(exc).__name__, "message": "Database admission check failed"}))
        return 3
    finally:
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
