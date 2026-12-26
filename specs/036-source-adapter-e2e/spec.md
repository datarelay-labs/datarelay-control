# 036 Source adapter E2E (development platform)

## Purpose

Continuously verify `S3_OBJECT_POLLING`, `DATABASE_QUERY`, and `REMOTE_FILE_POLLING` through the normal **Connector → Source → Stream → Mapping → Enrichment → Route → Destination → Checkpoint** pipeline using **local fixtures only** (no AWS, no external SFTP, no production databases).

Direct **SYSLOG_UDP**, **SYSLOG_TCP**, and **SYSLOG_TLS** destination coverage (same pipeline assertions as webhook: `run-once`, `route_send_success`, checkpoint only after delivery) lives in `tests/test_source_adapter_e2e.py` alongside WEBHOOK_POST cases; TLS uses in-process self-signed material under `tmp_path` (see `tests/syslog_tls_helpers.py`), not committed certificates.

## Rules

- Fixtures are private loopback processes started by `scripts/test/native-source-fixtures.sh` (MinIO, fixture PostgreSQL on `55433`, SFTP on `22222`).
- The platform catalog is the runner's private `gdc_pytest` catalog; relational query fixtures use the isolated **`gdc_query_fixture`** database on the fixture PostgreSQL cluster.
- Checkpoint semantics follow `specs/002-runtime-pipeline/spec.md` (update only after successful destination delivery).
- Tests are opt-in via pytest marker `source_e2e` and the Native runner mode `source` (`scripts/test/run-native-backend.sh`).

## Operator entry points

- Documentation: `docs/testing/source-adapter-e2e.md`
- Fixtures and seed: `scripts/test/native-source-fixtures.sh`, `scripts/test/native-source-seed.py`
- Run: `scripts/test/run-native-backend.sh PYTHON PG_BIN NEW_EVIDENCE source`
