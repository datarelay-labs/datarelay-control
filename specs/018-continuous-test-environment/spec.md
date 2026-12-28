# 018 Continuous test environment (development infrastructure)

## Purpose

Provide **isolated** test fixtures, shell entry points, CI workflows, and local history for **pytest WireMock E2E** and related regression checks during GDC development. This is **not** a product/runtime feature: no platform APIs or operator UI are added for watch mode.

2026-12-23 owner decision: Docker is removed from the product, deployment, development, test and CI. The isolated environment is the Native runner (`scripts/test/run-native-backend.sh`), which provisions a private PostgreSQL 16 cluster and pinned loopback fixtures per run.

## Rules

- **PostgreSQL only** for the test database; never SQLite as a shortcut.
- Test fixtures must **not** bind or overwrite developer or operator database ports; the Native runner refuses occupied fixture ports.
- **No** changes to StreamRunner transaction ownership, checkpoint semantics, or delivery order (see constitution and `specs/002-runtime-pipeline/spec.md`).
- **No** destructive operations against operator databases; resets touch only runner-owned private test data.
- E2E remains **real pytest execution** against WireMock and PostgreSQL; no bypass of the regression harness.

## Deliverables

- `scripts/test/run-native-backend.sh` — focused, smoke, regression, source, runtime and full modes.
- `scripts/testing/` — smoke/regression/focused runners, `watch-e2e.sh`.
- `.test-history/` — local artifacts (gitignored); optional flaky transition files.
- `.github/workflows/` — backend-focused, frontend build, `e2e-smoke`, `e2e-regression`.
- Operator docs under `docs/testing/backend-full-test.md`, `regression-policy.md`, `cursor-development-workflow.md`.

## References

- WireMock E2E scope: `specs/014-wiremock-template-e2e/spec.md`
- Operator E2E notes: `docs/testing/e2e-regression.md`
