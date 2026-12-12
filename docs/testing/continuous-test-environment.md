# Continuous native test environment

Development only. Follow [native deployment contract](../deployment/native-linux-contract.md) and [spec 018](../../specs/018-continuous-test-environment/spec.md). Native automation is pending conversion.

## Components and isolation

- PostgreSQL with dedicated loopback port, test-only data directory and allowlisted catalog; separate from the developer or operator database.
- WireMock, HTTP echo and raw TCP/UDP syslog sink as native fixture processes. Keep the existing endpoint and fixture contracts.
- Host Python virtualenv for pytest; Node for frontend tests.
- Retain local JUnit, smoke history, failure logs and service log tails under `.test-history/`.

## Workflow

Provision dependencies and verify their readiness; run migrations against the test-only catalog; seed fixtures; execute focused, smoke and full regression suites; retain exact-HEAD evidence. Watch mode must preserve interval/backoff behavior and report transitions without masking failure. Default interval 300 seconds; use 60 seconds only for bounded active debugging.

Stop only test-owned processes. Destructive reset is restricted to explicitly confirmed test-only state and must never touch operator data. Native start/stop/reset/watch runners and CI must be reconciled before their existing entrypoints are used.

Synthetic operational continuous validation is a separate product subsystem; see [continuous validation](continuous-validation.md). See [E2E regression](e2e-regression.md) and [regression policy](regression-policy.md).
