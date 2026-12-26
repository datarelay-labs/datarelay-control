# 038 — Release candidate deployment packaging

## Purpose

Define **operator-facing** release packaging for the Generic Data Connector Platform: scripted install/upgrade, PostgreSQL backup/restore, TLS material, CI validation workflows, and English deployment documentation.

2026-12-23 owner decision: Docker is removed from the product, deployment, development, test and CI. Native Linux (Ubuntu 24.04, Python 3.12, PostgreSQL 16, systemd, host nginx) is the only supported path. The release packaging requirements are the Master WBS C-NATIVE-1–20 items, designed in `docs/architecture/native-linux-install.md`.

## Non-goals

- Changing StreamRunner, checkpoint semantics, routing, or RBAC behavior.
- Replacing existing focused GitHub Actions workflows (`backend-focused.yml`, `frontend-focused.yml`, etc.); new workflows are additive CI validation entrypoints.
- Running heavy full E2E on every pull request.
- SQLite or any non-PostgreSQL catalog database.

## Requirements

### Release scripts

- Native install, upgrade, rollback, backup, restore and uninstall live under `scripts/native-install/` with systemd units and templates under `packaging/native/`.
- The signed air-gapped bundle is verified before any effect (`scripts/native-install/verify-native-bundle.sh`).

### CI

- `backend-tests.yml` runs the Native backend runner (`scripts/test/run-native-backend.sh`) with a private PostgreSQL 16 cluster; `frontend-tests.yml` runs frontend test+build; native install contracts are validated by the native workflows.

### Documentation

- English guides under `docs/deployment/native-*.md` and `docs/deployment/release-checklist.md`.

## Safety invariants

- PostgreSQL-only platform database policy.
- No automated deletion of user-created connectors, streams, destinations, routes, mappings, checkpoints, or seeds.
- No SQLite fallback.
- Release automation must not delete database clusters or data directories; uninstall keeps data by default and purges only on explicit request.
