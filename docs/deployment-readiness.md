# Deployment readiness and admin bootstrap

This page defines the initial administrator contract. Native Linux (Ubuntu 24.04, Python 3.12, PostgreSQL 16, systemd, host nginx) is the only supported deployment path; see the [Native Linux installation guide](deployment/native-install-guide.md).

## Canonical admin bootstrap contract

- Username: `admin`
- Default password: `admin`
- Optional password source: `GDC_SEED_ADMIN_PASSWORD`

If `GDC_SEED_ADMIN_PASSWORD` is unset, bootstrap creates `admin/admin` with `must_change_password=true`. An existing database keeps its current admin password.

## Deterministic startup order

1. PostgreSQL is reachable and the catalog exists.
2. `alembic upgrade head` runs (the native migrate unit).
3. `python -m app.db.seed --platform-admin-only` creates `admin` only when it is missing.
4. FastAPI starts.

Readiness is not allowed to pass only because an `admin` row exists: `POST /api/v1/auth/login` must succeed with `admin` and the configured bootstrap password and return an `access_token`.

When the persisted admin password no longer matches the bootstrap source (for example after an in-UI password change), reset it explicitly as described in [Platform admin password reset](operations/admin-password-reset.md) (never automatic; preserves connectors, streams, routes and other operational data). Expect `password_reconcile: true` and `password_reconcile_reason: explicit_reset` when the hash was stale.

## Production safety

Production bootstrap uses the fixed default `admin/admin` when `GDC_SEED_ADMIN_PASSWORD` is unset, and immediately gates normal access with `must_change_password=true`.

Existing production admin password hashes are not reconciled by default. Set `GDC_RECONCILE_ADMIN_PASSWORD=true` (or pass `--reconcile-admin-password`) only for an explicit recovery operation with `GDC_SEED_ADMIN_PASSWORD` set.
