# 038 — Native release packaging

**Current contract:** [Native Linux deployment and validation](../../docs/deployment/native-linux-contract.md), owner decision 2026-12-12. Implementation and qualification pending.

## Requirements

- Native installer: provision OS dependencies, restricted service account, Python environment, native PostgreSQL, frontend and Nginx; generate protected configuration; apply migrations, seed first-install admin and start native services.
- Native upgrade: backup-first, migration-aware, versioned artifacts, preserve application state and operator data, verify service health and rollback.
- Native offline package: complete OS/Python dependency artifacts, frontend, compiled extension when required, service configuration, licenses and verified checksums; no network on installation host.
- Native CI: exact artifact build/import and clean-host install/upgrade/restore qualification. Preserve all existing deterministic and actual browser acceptance gates.
- PostgreSQL-only catalog; never delete, truncate or reset operator data. No change to StreamRunner, checkpoints, routing or RBAC.
- Production authentication, TLS and secret validation must fail closed. Keep application/DB listeners private and lab infrastructure separate.

The existing release automation is not compliant with this contract until migrated. No release status changes are implied by this specification update.
