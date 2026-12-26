# Source adapter E2E (S3, DATABASE_QUERY, REMOTE_FILE_POLLING)

This suite exercises non-HTTP sources against **local native fixtures** only (MinIO-compatible S3, isolated PostgreSQL for SQL queries, SFTP). It does not use AWS, external SFTP, or the operator production database.

For StreamRunner pipeline coverage including **WEBHOOK_RECEIVER**, multi-route fan-out, observability APIs, and focused pytest markers (`e2e_runtime`), see [External runtime E2E](./external-runtime-e2e.md).

## Fixtures

The Native runner starts private, loopback-only fixtures (`scripts/test/native-source-fixtures.sh`) in its own work directory:

| Fixture | Role | Loopback port |
| --- | --- | --- |
| Private PostgreSQL 16 cluster | **`gdc_pytest`** platform catalog | chosen by the runner |
| WireMock (pinned standalone jar) | Webhook sink for delivery assertions | `127.0.0.1:28080` |
| MinIO (pinned binary) | S3-compatible object store | `127.0.0.1:59000` (API), `127.0.0.1:59001` (console) |
| Fixture PostgreSQL cluster | Fixture DB `gdc_query_fixture` for `DATABASE_QUERY` | `127.0.0.1:55433` |
| SFTP fixture (`scripts/test/native-sftp-fixture.py`) | Remote file polling (`gdc` / `devlab123`) | `127.0.0.1:22222` |

## How to run locally

From the repository root:

```bash
bash scripts/test/run-native-backend.sh "$(command -v python3.12)" /usr/lib/postgresql/16/bin "$(mktemp -d)/evidence" source
```

## Environment overrides

| Variable | Default | Purpose |
| --- | --- | --- |
| `TEST_DATABASE_URL` | `postgresql://gdc:gdc@127.0.0.1:55441/gdc_pytest` | **Pytest-only** platform catalog (never `gdc` while the API uses it) |
| `WIREMOCK_BASE_URL` | `http://127.0.0.1:28080` | Webhook target host for WireMock |
| `SOURCE_E2E_MINIO_ENDPOINT` | `http://127.0.0.1:59000` | MinIO API URL |
| `SOURCE_E2E_MINIO_BUCKET` | `gdc-source-e2e` | Bucket created by the seed script |
| `SOURCE_E2E_PG_FIXTURE_URL` | `postgresql://gdc_fixture:gdc_fixture_pw@127.0.0.1:55433/gdc_query_fixture` | Fixture DB for `DATABASE_QUERY` tests |

## Troubleshooting

- **`Source fixture port occupied`**: free ports 55433, 59000, 59001 and 22222 (`ss -lntp | grep -E '55433|59000|59001|22222'`) and re-run.
- **All tests skipped**: confirm `curl -sf "$WIREMOCK_BASE_URL/__admin/mappings"` works and the runner's evidence logs show the fixtures started.
- **WireMock 404 on webhook delivery**: the pytest module registers a permissive `POST /source-e2e/*` stub via `ensure_source_e2e_webhook_stub` before each run. For manual runs against WireMock, add the same mapping.

The runner removes its private fixtures and data when it exits.
