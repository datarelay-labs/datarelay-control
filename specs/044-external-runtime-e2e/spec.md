# 044 External runtime E2E (real fixtures)

## Purpose

Opt-in pytest coverage that validates the **StreamRunner** runtime pipeline against real external services (MinIO, fixture PostgreSQL, SFTP, WireMock), not mock-only adapter shortcuts.

## Scope

- `tests/test_external_runtime_e2e.py` with markers `e2e_runtime`, `e2e_external`, `minio`, `sftp`, `webhook`
- Shared helpers `tests/e2e_runtime_helpers.py`
- Native fixtures from `scripts/test/native-source-fixtures.sh` plus the runner's WireMock fixture
- Runner: `scripts/test/run-native-backend.sh` mode `runtime`
- Operator doc: `docs/testing/external-runtime-e2e.md`

## Non-goals

- Bypassing StreamRunner or alternate E2E-only execution paths
- SQLite or non-PostgreSQL platform DB
- Fake runtime metric generators

## Architecture alignment

- Checkpoint after successful delivery only (`specs/002-runtime-pipeline/spec.md`)
- Source adapters via `SourceAdapterRegistry` (`specs/001-core-architecture/spec.md`)
- Mapping / Enrichment separation preserved
- Structured `delivery_logs` for committed outcomes

## Overlap

`tests/test_source_adapter_e2e.py` (`source_e2e`) remains for SYSLOG delivery matrix and historical CI; new work should prefer `e2e_runtime` for pipeline + observability scenarios.
