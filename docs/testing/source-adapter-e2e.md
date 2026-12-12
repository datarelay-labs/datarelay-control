# Source adapter E2E (S3, DATABASE_QUERY, REMOTE_FILE_POLLING)

> Native-only execution is required; the existing automation must be migrated and qualified before this workflow is supported. See the native deployment contract. No scenario may be skipped or weakened.

This suite exercises non-HTTP sources against **local native fixtures** only (MinIO-compatible S3, isolated PostgreSQL for SQL queries, SFTP). It does not use AWS, external SFTP, or the operator production database.

For StreamRunner pipeline coverage including **WEBHOOK_RECEIVER**, multi-route fan-out, observability APIs, and focused pytest markers (`e2e_runtime`), see [External runtime E2E](./external-runtime-e2e.md).

## Services

| Service | Role | Published host port (bind address) |
| --- | --- | --- |
| `postgres-test` | PostgreSQL server: **`gdc`** (API/lab) + **`gdc_pytest`** (host pytest) | `127.0.0.1:55441` |
| `wiremock-test` | Webhook sink for delivery assertions | `127.0.0.1:28080` |
| `webhook-receiver-test` | Optional echo server | `127.0.0.1:18091` |
| `minio-test` | S3-compatible object store | `127.0.0.1:59000` (API), `127.0.0.1:59001` (console) |
| `postgres-query-test` | Fixture DB `gdc_query_fixture` for `DATABASE_QUERY` | `127.0.0.1:55433` |
| `sftp-test` | native OpenSSH/SFTP (`gdc` / `devlab123`, chroot `upload`) | `127.0.0.1:22222` |

Bind fixture ports to **loopback** to avoid unintended exposure on the LAN.

## How to run locally

In a host virtualenv, provision the native fixture processes listed above, using dedicated loopback endpoints, fixture credentials and a test-only PostgreSQL catalog. Seed deterministic sample objects, query rows and remote files; confirm each endpoint is ready before running `python -m pytest -m source_e2e`. Missing required fixtures are a qualification failure, not a successful skip. Existing fixture provisioning and cleanup scripts require native conversion.

## Environment overrides

| Variable | Default | Purpose |
| --- | --- | --- |
| `TEST_DATABASE_URL` | `postgresql://gdc:gdc@127.0.0.1:55441/gdc_pytest` | **Pytest-only** platform catalog (never `gdc` while the API uses it) |
| `WIREMOCK_BASE_URL` | `http://127.0.0.1:28080` | Webhook target host for WireMock |
| `SOURCE_E2E_MINIO_ENDPOINT` | `http://127.0.0.1:59000` | MinIO API URL |
| `SOURCE_E2E_MINIO_BUCKET` | `gdc-source-e2e` | Bucket created by the seed script |
| `SOURCE_E2E_PG_FIXTURE_URL` | `postgresql://gdc_fixture:gdc_fixture_pw@127.0.0.1:55433/gdc_query_fixture` | Fixture DB for `DATABASE_QUERY` tests |

## Troubleshooting

- **All tests skipped**: start the native fixture processes and verify the test PostgreSQL service; confirm `curl -sf "$WIREMOCK_BASE_URL/__admin/mappings"` works.
- **MinIO / SFTP / fixture DB skips**: seed fixtures through the verified native endpoints after services are ready; verify ports with `ss -lntp | grep -E '59000|55433|22222'`.
- **Connection errors from pytest to databases**: keep `host` as `127.0.0.1` when running pytest on the host.
- **Stale MinIO data**: reset only an explicitly authorized disposable MinIO fixture data directory (see cleanup below).
- **WireMock 404 on webhook delivery**: the pytest module registers a permissive `POST /source-e2e/*` stub via `ensure_source_e2e_webhook_stub` before each run. For manual runs against WireMock, add the same mapping or send webhooks to `http://127.0.0.1:18091/...` (native HTTP echo) which returns HTTP 200.

## Cleanup

Stop only test-owned fixture processes. Preserve fixture data by default; reset only explicitly authorized disposable test state.
