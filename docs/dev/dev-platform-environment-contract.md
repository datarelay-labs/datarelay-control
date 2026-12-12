# Native development platform environment contract

Follow [native deployment contract](../deployment/native-linux-contract.md). Provision native PostgreSQL, Python virtualenv, Node and any required native fixture processes. Development application state and test state must be isolated.

- Platform catalog: existing `gdc` with explicit `DATABASE_URL`. Preserve admin password, configuration and persisted entities.
- Pytest uses only an allowlisted isolated test catalog and dedicated ports/data directories.
- Use explicit fixture endpoints for WireMock, HTTP echo, syslog, S3, database query and SSH/SFTP. Verify readiness before seeding or starting the app.
- Migrate the intended catalog, run first-install admin bootstrap if required, and start Uvicorn and Vite as host processes. Verify authenticated health, inventory, runtime activity and logs.
- Preserve the 5–20 EPS invariant for visible validation; keep lab fixtures out of production.

The former platform bootstrap and automated lab scripts require native conversion. Do not invoke them until their behavior is reconciled and qualified.
