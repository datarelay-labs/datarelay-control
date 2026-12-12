# Native upgrade and recovery

**Status: native upgrade/rollback automation pending qualification.** Follow [native deployment contract](native-linux-contract.md).

1. Identify the running revision, installed artifact, database catalog, configuration, migrations and service state.
2. Take and verify an application database backup using [backup and restore](backup-restore.md); preserve configuration, credentials and TLS material securely.
3. Verify the new release artifacts and stage them in a separate release directory. Ensure OS/Python ABI compatibility and dependency completeness.
4. Quiesce data collection and delivery using the approved maintenance process. Apply migrations once against the correct database using the installed application environment.
5. Switch to the new verified release and restart the affected native services. Verify authentication, health, migration head, delivery and checkpoint persistence.
6. On failure, preserve logs/evidence, stop further changes and use the approved backup/recovery plan. Restore only with explicit authorization and an isolated rehearsal; do not automatically rewind live data or checkpoints.

Do not claim this workflow is automated or supported until the exact native upgrade and recovery path has been implemented and validated.
