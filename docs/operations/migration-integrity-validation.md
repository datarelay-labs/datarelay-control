# Migration integrity validation and admin password recovery

Operational checklist for confirming Alembic/`alembic_version` alignment with this repository, validating **`migration_integrity`** in the API, and safely recovering platform admin login. This page documents **procedures only** — it does not replace migrations, StreamRunner, or `delivery_logs` schema work.

**Related:** `docs/operations/migration-recovery-runbook.md` (orphan revisions, `validate-migrations`, backups).

---

## 1. Admin password reconciliation and reset (platform `admin` only)

The seed CLI can **create** `admin` when missing, **reconcile** stale hashes to `GDC_SEED_ADMIN_PASSWORD`, or **reset the password hash** for the existing platform admin when explicitly requested.

| Goal | Command (in the installed application virtualenv) |
|------|------------------------------------------------------|
| Create `admin` only if absent | `python -m app.db.seed --platform-admin-only` |
| Reconcile stale `admin` hash to the canonical password | `GDC_SEED_ADMIN_PASSWORD='…'` (8+ characters) + `GDC_RECONCILE_ADMIN_PASSWORD=true` + `python -m app.db.seed --platform-admin-only` (or `--reconcile-admin-password`) |
| Force reset password hash if `admin` exists, or create if missing | `GDC_SEED_ADMIN_PASSWORD='…'` (8+ characters) + `python -m app.db.seed --platform-admin-only --reset-platform-admin-password` |
| Operator script (recommended) | `GDC_SEED_ADMIN_PASSWORD='…' ./scripts/admin/reset-admin-password.sh` |

Rules:

- Default bootstrap/install never reconciles an existing `admin` password (even when `GDC_SEED_ADMIN_PASSWORD` is set). Use `GDC_RECONCILE_ADMIN_PASSWORD=true`, `--reconcile-admin-password`, or `./scripts/admin/reset-admin-password.sh` for explicit recovery only.
- Production has no implicit reconciliation; set `GDC_RECONCILE_ADMIN_PASSWORD=true` or pass `--reconcile-admin-password` with `GDC_SEED_ADMIN_PASSWORD` set.
- **`--reset-platform-admin-password` requires `--platform-admin-only`** (CLI rejects otherwise).
- When **updating an existing** `admin` row, **`GDC_SEED_ADMIN_PASSWORD` must be set** and at least 8 characters.
- Only the **`admin`** platform user row is touched; no full DB seed, no demo connector data, no truncation.
- Successful reconciliation or reset bumps **`token_version`** on that user (outstanding JWTs for that account are invalidated).

Example (native application environment; explicit authorized recovery only):

```bash
GDC_SEED_ADMIN_PASSWORD='YourSecurePw1!' GDC_RECONCILE_ADMIN_PASSWORD=true python -m app.db.seed --platform-admin-only
```

See also: `docs/deployment/install-guide.md` (bootstrap admin), `app/db/seed.py` module docstring.

---

## 2. Verify installed revision before running recovery

The installed application virtualenv and source revision must match the candidate whose seed flags and migration logic are being used. Do not assume a source checkout changed an installed service. Stage and verify the versioned native release before restarting any service. Native release orchestration remains pending qualification.

---

## 3. Alembic `upgrade head`

Apply the migration chain to the **same** database URL the API uses (see the installed service `DATABASE_URL` and `docs/operations/migration-recovery-runbook.md` for catalog naming).

**One-off (typical):**

```bash
python -m alembic upgrade head
```

**Pre-check (recommended):**

```bash
python -m app.db.validate_migrations --pre-upgrade
```

Do **not** skip a failing orphan/unknown revision without following `migration-recovery-runbook.md`.

---

## 4. API restart after migration or stamp changes

`GET /api/v1/runtime/status` and **`migration_integrity`** (and related fields such as `alembic_revision`) reflect a **startup snapshot** captured when the API process evaluated DB readiness (`evaluate_startup_readiness`).

If you:

- run `alembic upgrade head`, or  
- change `alembic_version` (including `alembic stamp`),

the live database is updated **immediately**, but the **in-memory snapshot may still show the old state** (`db_revision: null`, stale errors) until the process restarts.

**After an approved migration or stamp, restart the intended native API service using its installed systemd unit.**

Wait for `/health` and native service readiness before re-checking `migration_integrity`.

---

## 5. Verifying `migration_integrity` (authenticated endpoints)

Obtain a JWT (e.g. administrator login), then:

| Endpoint | Purpose |
|---------|---------|
| `GET /api/v1/runtime/status` | Top-level `migration_integrity`, `alembic_revision`, `schema_ready`, `degraded_reason` |
| `GET /api/v1/admin/maintenance/health` | **Administrator** maintenance dashboard payload; `panels.migrations.migration_integrity` and `overall` |

**Healthy baseline (current repo head):**

- HTTP **200**
- `migration_integrity.ok` **true**, `migration_integrity.status` **`ok`**
- `migration_integrity.errors` **empty**
- `alembic_revision` matches repository head (see `migration-recovery-runbook.md` — e.g. `20260513_0019_must_change_pw`)

Example (replace `TOKEN`):

```bash
curl -sS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/api/v1/runtime/status
curl -sS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8000/api/v1/admin/maintenance/health
```

---

## 6. Playwright operator smoke (steady password)

The **operator-auth-runtime-smoke** test probes live auth (`REQUIRE_AUTH=true`) and UI flows. Set the steady-state operator password used after bootstrap:

```bash
cd frontend
PLAYWRIGHT_E2E_PASSWORD='admin' npx playwright test operator-auth-runtime-smoke
```

Optional: `PLAYWRIGHT_API_BASE_URL` (defaults to `http://127.0.0.1:8000`). The suite uses Vite’s dev server with `/api` proxy; ensure the API is reachable.

---

## 7. Forbidden operations (safety)

Unless explicitly approved for a **dedicated disposable** environment, **do not**:

- Reset or drop the database (`db reset`, wipe volume data, etc.).
- Delete database data directories or other persistent state.
- **Truncate** `delivery_logs` (or other production tables) as a “quick fix” for migration or auth issues.
- Run **`git reset`** or delete migration files to silence Alembic errors.

Use backups, `migration-recovery-runbook.md`, and stamped upgrades instead.

---

## 8. Troubleshooting

### `USER_AUTH_FAILED` on `POST /api/v1/auth/login`

- Wrong password, stale hash, inactive row, or **no `admin` row** yet.
- **Fix:** In development, rerun the canonical platform bootstrap or seed with **`--reconcile-admin-password`** and `GDC_SEED_ADMIN_PASSWORD`. In production, perform that reconciliation only as an explicit recovery operation (see §1).
- After a reset, **re-login**; old JWTs may be invalid due to `token_version` bump.

### `GET /api/v1/runtime/status` returns **401** `AUTH_REQUIRED`

- Expected when **no `Authorization` header**; the smoke test asserts this for unauthenticated access.
- **Fix:** Log in and pass `Authorization: Bearer <access_token>`.

### `migration_integrity` shows stale `db_revision` / “No row in alembic_version” after upgrade

- **Cause:** API process still serving the **startup** snapshot from before the stamp/upgrade.
- **Fix:** Confirm `SELECT version_num FROM alembic_version;` in Postgres, then **restart `api`** (§4).

### Orphan revision **`20260513_0021_dl_parts`**

- **`alembic_version`** references a revision **not present** in this repository’s `alembic/versions/`.
- **Symptom:** `migration_integrity` errors, `alembic upgrade` / `alembic current` failures, maintenance migrations panel **ERROR**.
- **Fix:** Follow **`docs/operations/migration-recovery-runbook.md` § Orphan revision** (backup, inspect schema, validate, stamp or restore chain — never `down -v` / truncate / `git reset` as first resort).

---

## Validation snapshot (post-checklist)

A full green run typically includes:

- `admin` login OK with intended password
- `GET /api/v1/runtime/status` **200**, `migration_integrity` **ok**
- `GET /api/v1/admin/maintenance/health` **200**, `overall` **OK**
- `PLAYWRIGHT_E2E_PASSWORD=… npx playwright test operator-auth-runtime-smoke`
- `frontend`: `npm run build`, targeted Vitest as needed
- `pytest tests/test_seed_data.py tests/test_migration_integrity.py`
