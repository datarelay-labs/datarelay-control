# Full E2E Lab (Phase 2 Smoke + Phase 3 Matrix + Phase 4 Release Gate)

Unified lab + Playwright framework for connector → runtime → collector delivery.

## Purpose separation

| Purpose | Entry |
|---------|-------|
| Regression / Release (332 + XP) | `npm run test:smoke` / `test:matrix` / `release-gate:*` (Playwright against a prepared native lab) |
| Continuous operational lab | `e2e/continuous/` — `npm run continuous:validate` |
| Real SaaS E2E candidates | `e2e/real-apps/` |

See `e2e/continuous/PHASE_REPORT.md` for the tool-validation phase report.

## Quick start

The Playwright suites run against an already running native lab: the API/UI started on
the host, PostgreSQL 16, and the fixtures (WireMock, MinIO, SFTP, fixture PostgreSQL,
webhook/syslog collectors) reachable on loopback. Lab bring-up is not automated in this
directory. Point the suites at the lab with `PLAYWRIGHT_API_BASE_URL`, `PLAYWRIGHT_BASE_URL`
and the `SOURCE_E2E_*` / `GDC_E2E_*` variables.

```bash
cd e2e

# Phase 2 smoke / Phase 3 full matrix
npm run test:smoke
npm run test:matrix

# Reset lab fixtures (WireMock mappings, collectors, fixture PostgreSQL, MinIO)
bash lab/reset-fixtures.sh

# Merge + validate execution completeness
npm run results:merge
npm run results:validate

# Phase 4 Release Gate
npm run release-gate:evaluate -- --run-id phase33_final
npm run release-gate:compare-baseline
npm run release-gate:validate-evidence -- --commit "$(git rev-parse HEAD)" --run-id phase33_final
npm run release-gate:rc -- --run-id <a> --run-id <b>

# Fault injection (lab host API process only)
./lab/fault-inject.sh start api
./lab/fault-inject.sh stop api
./lab/fault-inject.sh reset
```

## When Full E2E runs (developers)

You do **not** need to run the Full Matrix (332) or Cross-Product (32,184) for routine PR work.

| Cadence | Who runs it | Scope |
| ------- | ----------- | ----- |
| PR | GitHub Actions (path-filtered) | Cheap/unit checks — see **CI** below. Does **not** run Full Matrix 332 or XP 32k. |
| Nightly (cron) | `e2e-regression.yml` | WireMock/syslog **pytest** regression (`e2e_regression`) — **not** the Playwright Full Matrix. |
| Full Matrix 332 / XP / Release Gate / Continuous | **Manual** (`npm` scripts under `e2e/`) | Explicit local or operator runs; **not** normal PR CI. |

Local use: smoke, a single scenario, an affected shard, Continuous Lab, or real-apps auth when debugging.

## Automatic resource cleanup

Every Full E2E run tracks created resource **IDs** in:

`e2e/reports/<run-id>/created-resources.json`

Lifecycle (success, failure, timeout, SIGINT/CI cancel best-effort):

```text
E2E execution
→ evidence collect
→ cleanup registered IDs (API-first)
→ validate cleanup
→ return original test exit code
```

Rules:

- Delete by **recorded IDs** only — never by `[FULL E2E]` name prefix alone.
- Do **not** delete general developer resources or `[DEV VALIDATION]` assets.
- Evidence is collected **before** cleanup; evidence files are retained.
- Cleanup success never upgrades a scenario FAIL to PASS.

### Manual cleanup commands

```bash
# Cleanup one run's registry
cd e2e
npm run cleanup -- --run-id <run-id>
npm run cleanup:validate -- --run-id <run-id>

# Inventory evidence-correlated leftovers, then cleanup owned registries only
npm run cleanup:stale

# Inspect leftovers without deleting
cd e2e && npm run cleanup:inventory -- --write-run-id inspect-$(date -u +%Y%m%d_%H%M%S)
# Review e2e/reports/inspect-*/ownership-inventory.json (unowned listed, not deleted)
```

## Scenario generation

```bash
cd e2e
npm run scenarios:generate
npm run scenarios:validate
npm run results:merge
npm run results:validate
```

Source of truth: `e2e/capabilities/data-relay-capabilities.yaml`  
Generated: `e2e/scenarios/generated/*.json`

## Release Gate pipeline

Release Gate tooling lives under `e2e/release-gate/` and is invoked **manually** (`npm run release-gate:*` under `e2e/`). There is **no** GitHub Actions workflow that runs Full Matrix → merge → Release Gate on a schedule.

```text
PR CI            → path-filtered backend/frontend + release-gate-unit (+ optional path E2E)
Manual Full Lab  → smoke / matrix / merge / release-gate evaluate (operator-driven)
Nightly CI       → WireMock pytest regression only (e2e-regression.yml)
Full 332 / XP    → not automatically executed by normal PR CI
```

Release PASS (when evaluating local evidence) requires:

- FAIL / BLOCKED / GAP / Missing = 0
- Browser and Route-ON scenarios complete; supported Route-OFF count is 0
- Smoke PASS + Coverage Validation PASS
- NOT_IMPLEMENTED not increased beyond baseline (current expected: 10, Phase A-D partials only)
- Evidence commit matches release target; result age within policy

Gate statuses: `PASS` | `FAIL` | `STALE` | `INCOMPLETE`

### Local Release Gate commands

```bash
cd e2e
npm run release-gate:evaluate -- --run-id <run-id>
npm run release-gate:validate-evidence -- --commit <sha> --run-id <run-id>
npm run release-gate:compare-baseline
npm run release-gate:rc -- --run-id <attempt1> --run-id <attempt2>
npm run release-gate:detect-shards -- --base origin/main-v2
```

### Baseline refresh (manual only — never auto in CI)

```bash
cd e2e
npm run scenarios:generate
npm run release-gate:build-baseline -- --run-id <latest-pass-run>
# Review diffs under e2e/release-gate/baseline/ then commit intentionally
```

### NOT_IMPLEMENTED change procedure

1. Update Capability Manifest status / limitations / evidence.
2. Regenerate scenarios (`npm run scenarios:generate`).
3. Re-run affected matrix; confirm NI count change is intentional.
4. Refresh `not-implemented-baseline.json` via `release-gate:build-baseline`.
5. Document rationale in PR — CI will fail on unexplained NI increase.

### Failure evidence

- Per scenario: `e2e/reports/<run-id>/<scenario-id>/`
- Merged: `e2e/reports/<run-id>/final/` (`matrix-summary.json`, `scenario-results.json`, `release-gate.json`, `flake-report.json`, `artifact-checksums.json`)

## Layout

| Path | Role |
| ---- | ---- |
| `e2e/lab/` | Fixtures, collectors, fixture reset, host API fault-inject |
| `e2e/framework/` | Driver, fixtures, evidence, resource registry/cleanup, matrix executor, merge |
| `e2e/scenarios/` | Matrix generator + coverage / execution validation |
| `e2e/release-gate/` | Phase 4 gate evaluation, baseline, flake, checksums |
| `e2e/smoke/` | Phase 2 smoke |
| `e2e/native-runtime/` | Native Linux runtime E2E (venv + `datarelay-dataplane` wheel + native PostgreSQL), wire-byte exact; see its README |
| `e2e/matrix/` | Phase 3 full matrix runner |
| `e2e/reports/` | Evidence + coverage + `final/` merged reports |

## CI

Actual workflows under `.github/workflows/` (there are **no** `full-e2e-*.yml` files):

| Workflow | When | Scope |
| -------- | ---- | ----- |
| `backend-tests.yml` | PR/push `main-v2` + dispatch | Path-filtered `detect-paths` → conditional `migration-validation` / `pytest-full` |
| `frontend-tests.yml` | PR/push `main-v2` + dispatch | Path-filtered `detect-paths` → conditional Vitest + build |
| `oss-v1-release-validation.yml` | PR/push `main-v2` + dispatch | Always-on cheap `release-gate-unit` (OSS gate + route-compare unit tests) |
| `e2e-smoke.yml` | PR (path-filtered) | WireMock + syslog pytest smoke |
| `e2e-regression.yml` | Push `main`/`main-v2` + nightly cron + dispatch | WireMock pytest full regression |
| `source-adapter-e2e.yml` | PR (path-filtered) + dispatch | Optional S3/DB/remote-file adapter E2E |
| `external-runtime-e2e.yml` | PR (path-filtered) + dispatch | Optional StreamRunner external runtime E2E |
| `backend-focused.yml` / `frontend-focused.yml` | PR (narrow paths) | Focused pytest / frontend build |

**Not automated by normal PR CI** (available as explicit/manual E2E tooling):

- Full Matrix 332 (`npm run test:matrix`)
- Cross-Product 32,184 runtime
- Continuous E2E Lab (`e2e/continuous/`, `npm run continuous:*`)
- Real-apps auth harnesses (`e2e/real-apps/`)
- Full Release Gate evaluate / RC consecutive Full Matrix PASS

## Notes

- Product `GDC_ROUTE_PROCESSING_ENABLED` default is **not** changed; only the lab uvicorn process uses the env file.
- API-seeded paths do not replace required Browser E2E coverage.
- Phase 1 mismatches remain `NOT_IMPLEMENTED` / `KNOWN_PRODUCT_GAP` — product code is out of scope.
- Outcomes: `PASS` | `FAIL` | `BLOCKED` | `NOT_APPLICABLE` | `NOT_IMPLEMENTED` | `KNOWN_PRODUCT_GAP` (no silent skips).
- Infra-only retries are recorded in matrix results; product failures are never retried.
- CI never auto-updates baselines.
