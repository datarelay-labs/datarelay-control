"""Explicit, additive optional MCP schema installation (v1).

Uses the existing product PostgreSQL catalog. Normal product Alembic/startup
does not execute this optional migration. No client or identity is provisioned.
"""
from pathlib import Path

from sqlalchemy import inspect, text
from sqlalchemy.dialects import postgresql

from app.native_mcp.admission import admissions
from app.native_mcp.browser_consent import requests
from app.native_mcp.grant_store import clients, client_revocations, grants, proofs

TABLES = (grants, proofs, clients, client_revocations, admissions, requests)
NAMES = frozenset(table.name for table in TABLES)
SCHEMA_V1 = Path(__file__).resolve().parents[2] / "packaging/native/mcp/schema-v1.sql"
_DIALECT = postgresql.dialect()


def _inspect(connection):
    if connection.dialect.name != "postgresql":
        raise ValueError("PostgreSQL required")
    if connection.execute(text("SELECT current_schema()")).scalar_one() != "public":
        raise ValueError("public product schema required")
    return inspect(connection)


def _validate(connection):
    inspector = _inspect(connection)
    for table in TABLES:
        # Runtime uses unqualified names. Reject a shadow table in search_path.
        if not connection.execute(text(
            "SELECT to_regclass(:name) = to_regclass(:qualified)"
        ), {"name": table.name, "qualified": "public." + table.name}).scalar_one():
            raise ValueError("missing or shadowed MCP table")
        actual = {c["name"]: c for c in inspector.get_columns(table.name, schema="public")}
        if set(actual) != set(table.columns.keys()):
            raise ValueError("MCP columns differ from v1")
        for column in table.columns:
            reflected = actual[column.name]
            if (reflected["type"].compile(dialect=_DIALECT) != column.type.compile(dialect=_DIALECT)
                    or reflected["nullable"] != column.nullable):
                raise ValueError("MCP column type or nullability differs from v1")
        pk = inspector.get_pk_constraint(table.name, schema="public")
        if pk["constrained_columns"] != list(table.primary_key.columns.keys()):
            raise ValueError("MCP primary key differs from v1")
        indexes = inspector.get_indexes(table.name, schema="public")
        for index in table.indexes:
            if not any(i["name"] == index.name
                       and i["column_names"] == list(index.columns.keys())
                       and not i["unique"] and not i.get("dialect_options", {}).get("postgresql_where")
                       for i in indexes):
                raise ValueError("MCP index differs from v1")
    fks = inspector.get_foreign_keys(proofs.name, schema="public")
    if not any(fk["constrained_columns"] == ["grant_id"]
               and fk["referred_table"] == grants.name
               and fk["referred_schema"] in (None, "public")
               and fk["referred_columns"] == ["id"]
               and fk["options"].get("ondelete") == "CASCADE" for fk in fks):
        raise ValueError("MCP grant foreign key differs from v1")
    # PostgreSQL canonicalizes IN to ANY(ARRAY[...]); compare the actual
    # validated constraints, not just their names or counts.
    checks = connection.execute(text("""
        SELECT c.relname, pg_get_expr(p.conbin, p.conrelid), p.convalidated
        FROM pg_constraint p JOIN pg_class c ON c.oid = p.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND p.contype = 'c'
          AND c.relname IN ('mcp_resource_grants', 'mcp_resource_proofs')
    """)).all()
    expressions = {(name, expression, validated) for name, expression, validated in checks}
    required = {
        (grants.name, "(generation >= 0)", True),
        (proofs.name, "((kind)::text = ANY ((ARRAY['code'::character varying, 'access'::character varying, 'refresh'::character varying])::text[]))", True),
    }
    if not required <= expressions:
        raise ValueError("MCP check constraints differ from v1")


def require_grant_schema(engine):
    """Read-only startup gate, never creates or repairs schema."""
    try:
        with engine.connect() as connection:
            _validate(connection)
    except Exception:
        raise RuntimeError("Control MCP grant schema is not ready") from None


def check_installation(engine, *, catalog, role, revision):
    """One bounded read-only snapshot of the exact native catalog and schema."""
    from app.db.migration_integrity import load_script_directory
    if engine.dialect.name != "postgresql" or load_script_directory().get_heads() != [revision]:
        raise ValueError("MCP candidate migration head differs")
    with engine.connect() as connection:
        connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        connection.execute(text("SET LOCAL statement_timeout = '8s'"))
        connection.execute(text("SET LOCAL lock_timeout = '2s'"))
        target = connection.execute(text("""
            SELECT current_database(), current_user, d.oid::bigint,
                   current_setting('server_version_num')::int,
                   pg_is_in_recovery(),
                   to_regclass('alembic_version') = to_regclass('public.alembic_version')
            FROM pg_database d WHERE d.datname = current_database()
        """)).one()
        if (target[0] != catalog or target[1] != role or type(target[2]) is not int
                or target[2] <= 0 or not 160000 <= target[3] < 170000
                or target[4] is not False or target[5] is not True):
            raise ValueError("MCP catalog identity differs")
        revisions = connection.execute(text("SELECT version_num FROM public.alembic_version")).scalars().all()
        if revisions != [revision]:
            raise ValueError("MCP product migration revision differs")
        _validate(connection)
        return {"catalog": catalog, "role": role, "database_oid": target[2],
                "server_version": target[3], "revision": revision, "schema_version": 1}


def provision_v1(engine):
    """Explicit operator migration. All-or-nothing; never repairs partial state.

    Returns True on fresh installation, False when the exact v1 schema already
    exists. Existing rows and revocations are preserved. No downgrade/drop.
    """
    with engine.begin() as connection:
        _inspect(connection)
        connection.execute(text("SET LOCAL lock_timeout = '2s'"))
        connection.execute(text("SELECT pg_advisory_xact_lock(184729163, 1)"))
        inspector = _inspect(connection)
        existing = NAMES & set(inspector.get_table_names(schema="public"))
        if existing:
            if existing != NAMES:
                raise RuntimeError("partial Control MCP schema; manual review required")
            _validate(connection)
            return False
        connection.exec_driver_sql(SCHEMA_V1.read_text(encoding="utf-8"))
        _validate(connection)
        return True



def main(argv=None):
    """Explicit installer operation; no automatic calls from API startup."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(description="Optional Control MCP schema v1")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--catalog", required=True, help="Expected existing product database name")
    args = parser.parse_args(argv)
    from app.database import engine
    from app.db.migration_integrity import load_script_directory, read_db_revision

    try:
        with engine.connect() as connection:
            catalog = connection.execute(text("SELECT current_database()")).scalar_one()
        if catalog != args.catalog:
            raise ValueError("catalog mismatch")
        heads = load_script_directory().get_heads()
        if len(heads) != 1 or read_db_revision(engine) != heads[0]:
            raise ValueError("product database migration head is not current")
        if args.apply:
            created = provision_v1(engine)
            print("Control MCP schema v1: installed" if created else "Control MCP schema v1: already ready")
        else:
            require_grant_schema(engine)
            print("Control MCP schema v1: ready")
        return 0
    except Exception:
        print("Control MCP schema operation refused; verify catalog, product migration and schema readiness.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
