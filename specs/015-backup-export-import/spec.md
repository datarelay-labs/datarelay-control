# 015 Backup, Export, Import (Phase 1)

## Purpose

Configuration portability and safe recovery: export/import JSON bundles, workspace snapshots, and clone connector/stream configuration **without** replacing the database, **without** changing StreamRunner transaction ownership, and **without** exporting plaintext credentials.

JSON workspace export/import is **configuration portability/migration only**. Database disaster recovery remains PostgreSQL backup/restore (see `docs/admin/backup-restore.md` and `docs/deployment/native-backup-restore.md`).

## Rules

- Read-only export endpoints; no `DROP`, `TRUNCATE`, or destructive restore.
- Import is **additive** or **clone** only: new primary keys; existing rows are not overwritten by ID.
- `mode=full_restore` is **retired** and must be rejected (fail closed). Do not reinterpret it as additive.
- Routes remain `stream_id` → `destination_id`; mapping and enrichment remain separate rows.
- Configuration transfer preserves persisted Stream protection, classification and policy rules, including their enabled state and conditions, as optional `protection_rules`, `classification_rules` and `policy_rules` arrays on each exported Stream. Older bundles without these keys remain supported.
- Imported and cloned rules receive new database identities and never carry source finding references or historical timestamps. Both flattened and nested governance Route overrides are remapped only to the transferred Stream's own Routes; stale foreign references are omitted.
- External export uses the existing secret masking and integrity checks. Preview and apply reject malformed, unsupported or still-masked Stream rule definitions rather than silently changing their meaning. A masked rule must be resolved and previewed again before transfer; direct Stream clone copies persisted rule configuration without external serialization.
- Checkpoint values in exports are **metadata only**; StreamRunner still owns runtime checkpoint updates after successful delivery.
- Exports carry no event data: field samples of the union schema are empty and the last delivered event of a checkpoint is left out. The resume position stays, so an additive import continues where the exported Stream stopped. Older files that still hold those parts import as before.
- Connector, stream and destination names that already exist need an explicit choice (skip or rename) on import.
- Secrets in `auth_json` and sensitive destination fields are **masked** in export JSON; operators re-enter credentials after import when needed.
- Merge/replace import is out of scope for Phase 1.

## API

Mounted under `/api/v1/backup/*` (see implementation).

## Non-Goals (Phase 1)

Binary DB backups, cloud sync, scheduled backups, encrypted vaults, multi-user ownership, remote repositories, full runtime replay, destructive JSON snapshot replacement.
