# Full backend pytest (reproducible)

Use the Native runner so the full suite never depends on whatever state a shared catalog was left in (schema drift, half-applied migrations, stale objects outside Alembic history).

**Important:** Host `pytest` must use **`gdc_pytest`** (or allow-listed `gdc_e2e_test` only). `tests/conftest.py` **refuses** `gdc` and other non-allow-listed catalogs so TRUNCATE/DROP never hits a running application database.

## Native runner

`scripts/test/run-native-backend.sh` is the backend test entry point locally and in the owned GitHub-hosted runner:

```bash
bash scripts/test/run-native-backend.sh PYTHON PG_BIN NEW_EVIDENCE [focused|smoke|regression|source|runtime|full]
```

It provisions a new private PostgreSQL 16 cluster with `PG_BIN`, starts the pinned native external fixtures the mode needs (WireMock for `smoke`/`regression`/`full`; fixture PostgreSQL, MinIO and SFTP via `scripts/test/native-source-fixtures.sh` for `source`/`runtime`/`full`), runs the selected pytest tree, and reports actual external group outcomes and the checkout commit/tree into `NEW_EVIDENCE`. The release qualification profile reuses that runner through `run-native-release-validation.sh full`; it requires the separately checked out exact candidate and does not run on a developer or production host.

## Running a subset of tests locally

```bash
export TEST_DATABASE_URL=postgresql://gdc:gdc@127.0.0.1:55432/gdc_pytest
python3 scripts/test/ensure_gdc_pytest_catalog.py
python3 -m pytest tests/test_jwt_session_auth.py -v
```

Do **not** export `TEST_DATABASE_URL` to `gdc` while the API is running on that catalog — pytest will exit early with a clear error, but misconfiguration elsewhere could still be risky.

## PostgreSQL-only

- The platform test catalog is PostgreSQL. The script does not configure SQLite.
- Do not point this script at production hosts or databases; it overwrites the process environment to the canonical pytest URL above.

## PostgreSQL-only

- The platform test catalog is PostgreSQL. No SQLite configuration exists.
- Do not point tests at production hosts or databases.

## CI

GitHub Actions job **Backend tests (CI validation)** runs the Native full runner (`.github/workflows/backend-tests.yml`). Each job starts from a new owned PostgreSQL 16 cluster; no existing schema reset is required for fixture provisioning. Migration graph and PostgreSQL-only configuration checks remain independent required checks.

## Troubleshooting

| Symptom | What to try |
|--------|----------------|
| `HTTP fixture port occupied` / `Source fixture port occupied` | Free the fixture ports (28080; 55433, 59000, 59001, 22222) and re-run. |
| Alembic `DuplicateTable` / drift on **gdc_pytest** | Use the Native runner, which always starts from a new private cluster. |
| `database "gdc_pytest" does not exist` | Run `python3 scripts/test/ensure_gdc_pytest_catalog.py` with `TEST_DATABASE_URL` set to the pytest URL. |

## Related

- `tests/conftest.py` — per-test truncation and migration helpers for **`gdc_pytest`** / `gdc_e2e_test` only.
- `tests/db_test_policy.py` — allowlist / guard for host pytest catalogs.
- `scripts/test/ensure_gdc_pytest_catalog.py` — idempotent `CREATE DATABASE` for the pytest catalog.
- `docs/testing/source-adapter-e2e.md` — source adapter fixtures.
