# Backfill Phase 2 — PostgreSQL test environment

This project uses **PostgreSQL only** for the application database (no SQLite). Backend pytest, Alembic migrations, and the Data Backfill Phase 2 tests must target the **isolated pytest catalog** (`gdc_pytest`) unless you explicitly override the URL with another **allow-listed** pytest database (see `tests/db_test_policy.py`).

## Standard connection string

```text
postgresql://gdc:gdc@127.0.0.1:55432/gdc_pytest
```

Set as `TEST_DATABASE_URL` and/or `DATABASE_URL` when running migrations or pytest. Do **not** use `gdc` for host pytest — that catalog is reserved for a running API.

## Local PostgreSQL

Use a local PostgreSQL 16 server reachable at the URL above, then ensure the pytest catalog exists:

```bash
export TEST_DATABASE_URL=postgresql://gdc:gdc@127.0.0.1:55432/gdc_pytest
python3 scripts/test/ensure_gdc_pytest_catalog.py
```

## Helper script

From the repository root:

```bash
./scripts/test/run-backfill-tests.sh
```

This script:

1. Validates `TEST_DATABASE_URL` against the pytest allowlist (`tests/db_test_policy.py`), then exports `DATABASE_URL` to the same value.
2. Drops and recreates the `public` schema on that database so `alembic upgrade head` is reliable after metadata-only pytest runs (use **only** on **`gdc_pytest`** or `gdc_e2e_test`; do not point at `gdc` or production catalogs).
3. Runs `python3 -m alembic upgrade head`.
4. Runs `pytest tests/test_backfill_foundation.py tests/test_backfill_worker_progress.py -q`.

Override the target database only when intentional:

```bash
TEST_DATABASE_URL='postgresql://gdc:gdc@127.0.0.1:55432/gdc_pytest' ./scripts/test/run-backfill-tests.sh
```

Do not set `TEST_DATABASE_URL` to a database that holds production or shared operator configuration; the helper script prepares `public` for migrations.

## Manual equivalents

```bash
export TEST_DATABASE_URL='postgresql://gdc:gdc@127.0.0.1:55432/gdc_pytest'
export DATABASE_URL="$TEST_DATABASE_URL"
python3 scripts/test/ensure_gdc_pytest_catalog.py
python3 -m alembic upgrade head
python3 -m pytest tests/test_backfill_foundation.py tests/test_backfill_worker_progress.py -q
```

## CI alignment

GitHub Actions backend jobs use the Native runner (`scripts/test/run-native-backend.sh`), which provisions a new private PostgreSQL 16 cluster per job.

## Related documentation

- [`docs/testing/e2e-regression.md`](e2e-regression.md) — WireMock regression suite.
- [`docs/testing/backend-full-test.md`](backend-full-test.md) — full backend pytest bootstrap.
- [`tests/conftest.py`](../../tests/conftest.py) — `TEST_DATABASE_URL` / schema reset fixtures.
