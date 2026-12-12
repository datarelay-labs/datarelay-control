# 018 Continuous test environment (development infrastructure)

Provide isolated native host processes, shell entry points, CI workflows and local history for pytest, WireMock E2E and regression checks. This is not a product/runtime feature.

- PostgreSQL only. Dedicated allowlisted test catalogs, ports, data directories and credentials; never reset the platform database.
- Native fixture services: WireMock, webhook echo, syslog TCP/UDP sink and additional scenario-specific services. Run pytest in an isolated host Python environment.
- Preserve StreamRunner transaction ownership, checkpoint-after-delivery and delivery order. Actual tests and failure evidence are mandatory; no synthetic PASS.
- Provide start/stop/reset, smoke, regression, focused runners and watch-mode support with explicit isolated-test guards. Retain logs under `.test-history/`.
- CI runs the same native test contract. Existing test orchestration must be converted and requalified; no test coverage is waived.

See [native deployment contract](../../docs/deployment/native-linux-contract.md), [continuous testing](../../docs/testing/continuous-test-environment.md), and [regression policy](../../docs/testing/regression-policy.md).
