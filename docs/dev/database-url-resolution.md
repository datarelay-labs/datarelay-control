# Native PostgreSQL database URL resolution

Set `DATABASE_URL` explicitly for the application and Alembic. The hostname and port must resolve from the Linux process that uses them. A local PostgreSQL instance normally listens on loopback; use the actual configured port and catalog. No SQLite fallback.

Use a different isolated service/catalog for tests. `TEST_DATABASE_URL` must target an allowlisted test catalog (`gdc_pytest` or `gdc_e2e_test`) and satisfy `tests/db_test_policy.py`. Never run pytest cleanup against `gdc` or operator data.

Run migrations with the same installed interpreter and configuration as the intended application. Check `pg_isready`, the configured database name, service listener and Alembic revision before changing state. Never print URLs containing credentials.

See [native deployment contract](../deployment/native-linux-contract.md).
