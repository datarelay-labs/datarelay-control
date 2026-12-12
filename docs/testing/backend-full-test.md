# Full backend pytest — native host

Use a clean Python environment with repository requirements, an isolated native PostgreSQL server, and the required fixture endpoints. See [native deployment contract](../deployment/native-linux-contract.md).

- Set `TEST_DATABASE_URL` and `DATABASE_URL` to the dedicated allowlisted `gdc_pytest` or `gdc_e2e_test` catalog. Follow `tests/db_test_policy.py` for accepted host/port/credentials. Never point pytest at the running platform catalog `gdc`.
- Ensure the test catalog exists and the Alembic chain is at head. A schema reset requires explicit confirmation and may target only the dedicated test catalog.
- Provision and seed WireMock, webhook, syslog, MinIO, fixture PostgreSQL, SQL query targets and SFTP as needed by the suite. Verify their actual endpoints and readiness. Missing fixtures are not PASS.
- Run `python -m pytest tests/ -q --tb=short` in the host virtualenv; retain logs and exact-HEAD results. Validate migration graph with `python -m alembic heads`.
- CI must perform the same native setup and required tests. The existing full-test orchestration requires conversion before native full-regression qualification is possible.

For focused tests, select the relevant pytest paths without changing the catalog safety rules. See [source-adapter E2E](source-adapter-e2e.md).
