# Native Linux installation

Follow the [native deployment contract](native-linux-contract.md). **Status: native installer implementation and qualification pending.** This is a required installation sequence, not a supported one-command installer.

## Installation sequence

1. Provision a supported Linux host, Python environment, native PostgreSQL, and Nginx. Use the exact OS/Python/architecture compatibility matrix established by release qualification.
2. Create a restricted service account, protected configuration and persistent state directories. Provision a dedicated PostgreSQL database and role; set the application's `DATABASE_URL` explicitly.
3. Install the versioned application and dependencies into an isolated virtual environment. Install the matching compiled data-plane wheel when required by the release. Build the frontend at packaging time and install its static files.
4. Set unique secrets, `APP_ENV=production`, `REQUIRE_AUTH=true`, `AUTH_DEV_HEADER_TRUST=false`, and `ENABLE_DEV_VALIDATION_LAB=false`. Configure TLS and trusted proxy headers.
5. Back up any existing state. Run `alembic upgrade head` using the application's installed interpreter and intended database. Perform first-install admin bootstrap only; preserve existing passwords and data.
6. Start the installed systemd units, then the Nginx entrypoint. Keep the application and PostgreSQL listeners private.
7. Verify service health, migration revision, authenticated UI/API, data delivery, checkpoint state and restart persistence. Follow [production checklist](../release/production-checklist.md).

No release is qualified until the actual installer, exact artifacts and native service lifecycle pass clean-host verification. See [offline installation](offline-install.md), [upgrade](upgrade-guide.md) and [backup and restore](backup-restore.md).
