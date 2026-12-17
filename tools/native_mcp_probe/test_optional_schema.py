"""Optional schema provisioning against an isolated migrated product database."""
import pytest
from sqlalchemy import inspect, text
from tests.conftest import db_session, reset_db, db_engine, test_db_url, project_root, _guard_destructive_db_ops
from app.native_mcp.schema import NAMES, TABLES, main, provision_v1, require_grant_schema, check_installation


def test_optional_schema_fresh_idempotent_and_drift(db_session, db_engine, test_db_url):
    _guard_destructive_db_ops(test_db_url)
    assert db_engine.url.database == "gdc_pytest"
    assert not NAMES & set(inspect(db_engine).get_table_names(schema="public"))
    with pytest.raises(RuntimeError, match="not ready"):
        require_grant_schema(db_engine)
    try:
        assert main(['--check', '--catalog', 'wrong-fixture']) == 2
        assert main(['--check', '--catalog', 'gdc_pytest']) == 2
        assert main(['--apply', '--catalog', 'wrong-fixture']) == 2
        assert not NAMES & set(inspect(db_engine).get_table_names(schema='public'))
        assert main(['--apply', '--catalog', 'gdc_pytest']) == 0
        assert main(['--check', '--catalog', 'gdc_pytest']) == 0
        require_grant_schema(db_engine)
        from app.db.migration_integrity import load_script_directory
        head = load_script_directory().get_heads()[0]
        with db_engine.connect() as conn:
            role = conn.execute(text("SELECT current_user")).scalar_one()
        evidence = check_installation(db_engine, catalog="gdc_pytest", role=role, revision=head)
        assert evidence["schema_version"] == 1 and evidence["revision"] == head
        assert evidence["database_oid"] > 0
        with pytest.raises(ValueError, match="catalog"):
            check_installation(db_engine, catalog="wrong-fixture", role=role, revision=head)
        with pytest.raises(ValueError, match="head"):
            check_installation(db_engine, catalog="gdc_pytest", role=role, revision="wrong")
        with db_engine.begin() as conn:
            conn.execute(TABLES[3].insert().values(key="f"*64,issuer="https://fixture.invalid",
                resource="https://fixture.invalid/mcp",client_id="revoked-fixture"))
        assert provision_v1(db_engine) is False
        with db_engine.connect() as conn:
            assert conn.execute(TABLES[3].select()).one().client_id == "revoked-fixture"
        with db_engine.begin() as conn:
            conn.execute(text("ALTER TABLE mcp_resource_grants DROP CONSTRAINT mcp_resource_grants_generation_check"))
        with pytest.raises(RuntimeError, match="not ready"):
            require_grant_schema(db_engine)
        with pytest.raises(ValueError, match="check constraints"):
            provision_v1(db_engine)
        with db_engine.begin() as conn:
            conn.execute(text("ALTER TABLE mcp_resource_grants ADD CHECK (generation >= 0)"))
        require_grant_schema(db_engine)
        # A partial schema must never be auto-repaired, even if all other
        # tables contain durable state. This drop is confined to the test DB.
        with db_engine.begin() as conn:
            conn.execute(text("DROP TABLE mcp_browser_authorizations"))
        with pytest.raises(RuntimeError, match="partial"):
            provision_v1(db_engine)
        assert "mcp_browser_authorizations" not in inspect(db_engine).get_table_names(schema="public")
        with db_engine.connect() as conn:
            assert conn.execute(TABLES[3].select()).one().client_id == "revoked-fixture"
    finally:
        for table in reversed(TABLES):
            table.drop(db_engine, checkfirst=True)
