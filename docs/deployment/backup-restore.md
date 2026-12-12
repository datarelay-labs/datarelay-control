# PostgreSQL backup and restore

Use native PostgreSQL client utilities and the established [database backup/restore runbook](../admin/backup-restore.md). The application database is separate from JSON configuration export.

- Set `DATABASE_URL` to the intended catalog using secure configuration; never expose credentials in logs.
- Use `scripts/ops/backup-postgres.sh` for read-only custom-format dumps and their SHA-256 receipts. Protect the dump, digest, configuration and TLS material.
- Validate the archive and rehearse recovery against a separate database before approving a production restore.
- `scripts/ops/restore-postgres.sh` requires explicit confirmation, matching checksum evidence and a pre-restore backup. Never run it against an operator database without authorization.
- Preserve checkpoints, runtime data and migration history. Verify schema, authentication, application service health and delivery after recovery.

Native release-level backup/upgrade/rollback orchestration remains subject to [native deployment qualification](native-linux-contract.md).
