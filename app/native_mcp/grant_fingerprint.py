"""Read-only bounded-memory MCP grant state evidence for native maintenance.

No row data or token material is returned. The catalog and schema are
validated in the same repeatable-read snapshot as the six table digests.
"""
import argparse
import hashlib
import json

from sqlalchemy import text
from app.native_mcp.schema import TABLES, _validate


def fingerprint(engine, *, catalog, role, revision, database_oid):
    from app.db.migration_integrity import load_script_directory
    if engine.dialect.name != "postgresql" or load_script_directory().get_heads() != [revision]:
        raise ValueError("MCP fingerprint candidate differs")
    digest = hashlib.sha256(b"control-mcp-grant-state-v1\x00")
    with engine.connect() as connection:
        connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        connection.execute(text("SET LOCAL statement_timeout = '15s'"))
        connection.execute(text("SET LOCAL lock_timeout = '2s'"))
        actual = connection.execute(text("""SELECT current_database(), current_user, pg_is_in_recovery(),
            d.oid::bigint, to_regclass('alembic_version') = to_regclass('public.alembic_version')
            FROM pg_database d WHERE d.datname = current_database()""")).one()
        if tuple(actual) != (catalog, role, False, database_oid, True):
            raise ValueError("MCP fingerprint catalog differs")
        if connection.execute(text("SELECT version_num FROM public.alembic_version")).scalars().all() != [revision]:
            raise ValueError("MCP fingerprint revision differs")
        _validate(connection)
        for table in sorted(TABLES, key=lambda t: t.name):
            # Identifiers are static ORM metadata, not caller input.
            order = ", ".join('"' + c.name + '"' for c in table.primary_key.columns)
            query = text('SELECT to_jsonb(t)::text FROM public."' + table.name + '" AS t ORDER BY ' + order)
            digest.update(table.name.encode() + b"\x00")
            count = 0
            with connection.execute(query.execution_options(yield_per=128)) as result:
                for value in result.scalars():
                    raw = value.encode("utf-8")
                    digest.update(len(raw).to_bytes(8, "big") + raw)
                    count += 1
            digest.update(count.to_bytes(8, "big"))
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    for field in ("catalog", "role", "revision"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--database-oid", required=True, type=int)
    args = parser.parse_args()
    try:
        from app.database import engine
        value = fingerprint(engine, **vars(args))
    except Exception:
        return 2
    print(json.dumps({"grant_state_sha256": value}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
