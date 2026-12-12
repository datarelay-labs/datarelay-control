# Native development validation lab

Follow [native deployment contract](../deployment/native-linux-contract.md). Native lab orchestration is pending conversion; this is the required behavior, not a ready-to-run command.

- Isolated development catalog, separate from production and pytest. Use verified native PostgreSQL, WireMock, HTTP echo, TCP/UDP syslog sink, MinIO, query fixture databases and SSH/SFTP targets as required.
- Keep existing endpoint, seed and feature flag contracts; only enable lab flags in development. Run migrations, seed the first-install admin only when necessary, start the backend and frontend on host processes, then verify health and authenticated UI.
- Keep `[DEV VALIDATION]` and `[DEV E2E]` fixtures separate from customer-created data. Preserve 5–20 EPS, checkpoint-after-delivery behavior, actual delivery results, visible fixture inventory, and continuous validation outcomes.
- Do not change existing admin passwords, delete persisted configuration, or reset the platform database. An explicitly authorized reset may target only a verified disposable test environment.
- Verify native fixture processes, endpoint readiness, test-owned data, logs and actual runtime activity. Stop only lab-owned processes.

See [full E2E lab](full-e2e-dev-validation.md), [visible E2E fixtures](visible-dev-e2e-fixtures.md), [source adapters](source-adapter-e2e.md) and [spec 032](../../specs/032-dev-validation-lab-source-expansion/spec.md).
