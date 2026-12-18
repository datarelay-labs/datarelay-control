# Native backup and restore

**Status: qualification candidate.** Backup, restore and repair are implemented internally but their public effect commands remain disabled. This guide describes the operational prerequisites and preservation requirements, not a released restore procedure.

The product backup directory is /var/lib/datarelay-control/backups (root-owned, mode 0700). Retain the archive, SHA-256 binding, exact version and revision evidence, and the optional protected configuration archive. The database alone is insufficient for encrypted data and identity protection: preserve ENCRYPTION_KEY, JWT/secret material, protection salt and TLS private key through approved secret storage. Treat every dump and configuration archive as sensitive.

## Planned operation

1. Observe the active version using the [install guide](native-install-guide.md). Check the intended backup point and storage capacity. Never overwrite an existing archive.
2. The qualified online backup must verify the actual effective release, database revision, dump format and digest; configuration capture is optional but essential to complete disaster recovery.
3. Before restore, verify the selected archive and identity. Explicitly exclude writers, preserve a pre-restore safety backup, stop the product runtime, and follow the supported database recovery procedure. Do not manually drop a database or edit a lifecycle receipt.
4. Dedicated restore is restricted to the original 16/drcontrol cluster and product database; external recovery uses the admitted DBA-managed database procedure. Preserve unrelated databases and roles.
5. Confirm actual restored data and revision, protected configuration, HTTPS, active release and runtime health. Exit 6 means uncertain recovery; preserve the receipt and safety archive instead of replaying a destructive action.

For upgrade-related recovery use the digest-bound plan in the [upgrade and rollback guide](native-upgrade-rollback.md). Use a separate disposable host to prove restoration before accepting an operational backup policy. The previous signed disposable BASE lifecycle run verified backup and restore on an installed host, including the safety backup, restored data and unchanged unrelated services. This is candidate-specific fixture evidence, not a released procedure or current-HEAD acceptance. See the [qualification ledger](https://github.com/datarelay-labs/datarelay-control/issues/354#issuecomment-7799109634).

The active engineering operations profile uses the Native fixture
restore-test entry point. It requires an independently admitted clean
GitHub-hosted checkout, unprivileged execution, existing PostgreSQL 16
binaries and test dependencies; it is not a command to run on the
operator database. A successful isolated PG test proves archive and
restore behavior, not the complete installed-host lifecycle. Public
backup and restore effects remain gated; no legacy container or shared
catalog reset is an acceptable fallback.
