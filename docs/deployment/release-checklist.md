# Release candidate checklist

Use this list before tagging a release candidate or promoting a build to staging/production.

## Pre-candidate user closure

After the product feature roadmap is complete, do **not** freeze a candidate or start full release qualification first. Execute the user-facing closure loop on an exact audit HEAD:

1. Browser Feature Scenario Reconciliation.
2. Batch bounded findings into fixes, merge them, and rerun Browser reconciliation until final PASS.
3. Full User E2E.
4. Batch bounded findings into fixes and rerun Full User E2E; if a fix changes browser-visible/product behavior, re-establish the affected Browser reconciliation gate first.
5. Require the final Browser PASS and final Full User E2E PASS on the same HEAD.
6. Only then freeze that HEAD as the release candidate and run the build/test/release qualification below.

A qualification failure that requires product changes unfreezes the candidate and returns execution to the affected user-test loop before a new candidate can be frozen.

## Build and tests

- [ ] Full backend CI entrypoint (matches GitHub Actions): the Native runner  
      `bash scripts/test/run-native-backend.sh PYTHON PG_BIN NEW_EVIDENCE full`  
      (owned private PostgreSQL 16 cluster; see `docs/testing/backend-full-test.md`).
- [ ] `python3 -m pytest tests/ -q` against a dedicated `gdc_pytest` catalog when iterating (still PostgreSQL-only).
- [ ] `cd frontend && npm ci && npm test -- --run && npm run build`.

## Configuration and secrets

- [ ] Native env file `/etc/datarelay-control/datarelay-control.env` written by the installer; **no real secrets** in git.
- [ ] `JWT_SECRET_KEY`, `SECRET_KEY`, `ENCRYPTION_KEY` and `GDC_PROTECTION_HASH_SALT` are strong and unique per environment.
- [ ] `REQUIRE_AUTH=true` for any externally reachable deployment.
- [ ] `ENABLE_DEV_VALIDATION_LAB=false` (and related `ENABLE_DEV_VALIDATION_*` flags false) on production-facing hosts.

## TLS (browser entry)

- [ ] PEM material present under `/var/lib/datarelay-control/tls/` and the generated nginx drop-in passes `nginx -t` (`docs/deployment/native-nginx.md`).
- [ ] `GDC_TRUST_PROXY_HEADERS` and public port hints (`GDC_PUBLIC_HTTPS_PORT`) match the operator network path.

## Database

- [ ] Alembic at `head` on the target database (the native migrate unit; see `docs/operations/migration-recovery-runbook.md`).
- [ ] Backup policy in place (native backup or enterprise backup) and restore drill documented (`docs/deployment/native-backup-restore.md`).
- [ ] Confirm **no** automated production DB reset scripts in deployment automation.

## Architecture guardrails (regression mindset)

- [ ] Connector ≠ Stream; Source ≠ Destination; Route is the only Stream → Destination path.
- [ ] Mapping before Enrichment; checkpoint only after successful delivery; delivery failures logged structurally in `delivery_logs`.
- [ ] StreamRunner remains the sole transaction owner for runtime writes.

## Post-deploy smoke

- [ ] `/health` via nginx HTTP and (if enabled) HTTPS.
- [ ] Authenticated session login and RBAC spot-check (Administrator vs Operator vs Viewer).
- [ ] One controlled stream dry-run or preview-only validation in a non-production workspace if available.

## Rollback readiness

- [ ] Last known-good signed bundle and Git SHA recorded.
- [ ] Recent backups under `/var/lib/datarelay-control/backups/` retained off-host if required by policy.

## Documentation pointers

- Install: `docs/deployment/native-install-guide.md`
- Upgrade and rollback: `docs/deployment/native-upgrade-rollback.md`
- Backup and restore: `docs/deployment/native-backup-restore.md`
- TLS: `docs/deployment/native-nginx.md`
