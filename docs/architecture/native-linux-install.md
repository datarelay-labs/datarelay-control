# Native Linux Install

**Role:** Derived design and implementation plan for installing Data Relay Control on a Linux host without Docker. It does not create product scope; authority is the Product Charter, the Master WBS native install amendment (2026-12-12, scope corrected 2026-12-17) and the current specs listed in [`source-of-truth-index.md`](source-of-truth-index.md).
**Status:** Internal implementation completed for WP-I-A/B/C; WP-I-D actual native-host qualification pending. Not merged, not deployed, not released.
**Decision:** Native Linux installation is the only active deployment roadmap. The owner instruction of 2026-12-17 supersedes earlier comparative deployment work: no container deployment development, comparative benchmark, baseline provisioning, or qualification obligation is part of this program. The existing unrelated frozen deployment and test assets are outside this roadmap cleanup.

This document is the implementation contract for the program. Later phases implement it item by item. Where a choice was open, the decision and its reason are recorded here so that implementers do not have to guess. File and line references were checked against branch `feat/control-native-install-20261212` at `1293d3d1`.

---

## 0. Owner decisions (2026-12-12; scope corrected 2026-12-17)

| # | Decision |
|---|---|
| D1 | Implement the active items 1–20 (section 4) in order; the former item 21 is retired from the active roadmap. |
| D2 | First supported target: Ubuntu 24.04 LTS (noble), x86_64, Python 3.12, PostgreSQL 16. |
| D3 | Native Linux is the sole active deployment target. Historical compatibility assets are not an active development or acceptance target. |
| D4 | Support native install, upgrade, rollback, backup, restore, uninstall and air-gapped install. |
| D5 | Never conflict with a PostgreSQL server or nginx that already exists on the host. |
| D6 | Manage every product process with systemd. |
| D7 | Native product operations must not depend on container infrastructure. |
| D8 | Remove the PostgreSQL superuser dependency and fix the protection-salt defect. |
| D9 | Ship an air-gapped bundle that contains every dependency. |
| D10 | Verify on real native hosts: full functionality, performance and the whole install lifecycle. |
| D11 | RHEL-family, Debian, ARM64 and other PostgreSQL majors are decided only after the first native release is stable. |

Unchanged: the product feature set, the Python control plane / Rust data plane split ([`rust-data-plane.md`](rust-data-plane.md)) and the delivery model **One Stream → Many Routes → Many Destinations** with Route Processing as the only runtime. The native install is a packaging and operations change (Product Charter: deploy/package lifecycle; Master WBS Phase D: installation validation). It is not a product feature.

## 1. Supported matrix and out of scope

| Dimension | Supported (first native release) |
|---|---|
| OS | Ubuntu 24.04 LTS server (noble), systemd as PID 1 |
| Architecture | x86_64 (amd64) |
| Python | System `python3.12` with `python3.12-venv` (Ubuntu package) |
| PostgreSQL | 16.x. Default: a dedicated cluster `16/drcontrol` from Ubuntu's `postgresql-16`. Optional: an external PostgreSQL 16 server given with `--database-url` |
| nginx | Ubuntu `nginx` package (1.24 in noble), or an nginx already on the host that includes `/etc/nginx/conf.d/*.conf` inside `http {}` |
| Init | systemd ≥ 255 (noble) |
| Security modules | AppArmor as shipped by Ubuntu (no nginx/PostgreSQL profile enforced by default) |

The preflight refuses any other OS, version or architecture with exit code 3 (section 9.2). It never "tries anyway".

Out of scope for this program, to be decided after the first native release is stable (D11) or by a separate owner decision:

- RHEL/Rocky/Alma, Debian, other Ubuntu releases, ARM64, PostgreSQL other than 16, SELinux policy.
- Migrating an existing **Docker** install to native. This needs `ENCRYPTION_KEY`, `SECRET_KEY`/`JWT_SECRET_KEY` and the protection salt carried over together with the database. It is recorded as an open owner decision, not designed here.
- Rotating the protection salt (section 6.4).
- PostgreSQL major upgrades (`pg_upgrade`). Product upgrades never change the PostgreSQL major.
- Running more than one product instance per host.
- High availability, clustering, container orchestration.

## 2. Code facts that shape the design

These facts were verified in the code. Several of them correct or sharpen the 2026-12-12 research report (`native-install-report.md`, owner workspace).

1. **Stream run locks must be shared across processes.** `app/runners/stream_runtime_lock.py:1-30` states that the locks are observed by sibling uvicorn workers *and* the standalone scheduler. The default directory is `$TMPDIR/gdc-stream-run-locks`, overridable with `GDC_STREAM_RUN_LOCK_DIR`. The report listed this as an assumption; it is a requirement. Today the Docker platform compose runs the API and scheduler in separate containers without a shared lock directory. That is an existing Docker gap; it is recorded here and not fixed by this program (Docker freeze).
2. **The connector catalog epoch file is cross-process too.** `app/connectors/read_cache.py:60-70` resolves `GDC_CONNECTORS_CACHE_EPOCH_PATH`, else `GDC_RUNTIME_DIR`, else `<tmp>/gdc-runtime-<uid>`. With systemd `PrivateTmp=` each unit gets its own `/tmp`, so both paths must point to a shared directory.
3. **No Docker install has ever set the protection salt.** `GDC_PROTECTION_HASH_SALT` defaults to `change-me-protection-salt` (`app/config.py:209`). `deploy/docker-compose.https.yml`, `deploy/docker-compose.offline.yml` and `docker-compose.platform.yml` pass explicit `environment:` blocks without it, `.dockerignore:21` excludes `.env`, `scripts/release/install.sh` (`bootstrap_env_secrets`, lines 686-828) and `scripts/offline/templates/scripts/install-offline.sh:171-174` never generate it, and `app/production_security.py` never checks it. Every existing Docker install therefore runs with the placeholder salt.
4. **Uvicorn would apply forwarded headers twice.** `app/main.py:247-256` installs `ProxyHeadersMiddleware` itself with validated trusted hosts when `GDC_TRUST_PROXY_HEADERS` is true. Uvicorn's own default (`--proxy-headers`, trusting `127.0.0.1`) would rewrite the client address first. Natively nginx connects from `127.0.0.1`, so the native API must run with `--no-proxy-headers`.
5. **The frontend build differs between the two Dockerfiles.** `docker/Dockerfile.frontend` builds with `VITE_OSS_RELEASE_MODE=true` and `VITE_AI_GATEWAY_FOUNDATION=false`; the `fe` stage of `docker/Dockerfile.api` (lines 7-14) does not set them. The native dist must use the `Dockerfile.frontend` environment, because that is what production users see today.
6. **Migration 0061 can be satisfied without a superuser.** `alembic/versions/20260630_0061_pg_stat_statements.py` runs `CREATE EXTENSION IF NOT EXISTS pg_stat_statements`. PostgreSQL checks `IF NOT EXISTS` before any privilege check, so if the extension already exists in the database the statement succeeds for any role. The migration integrity gate (`app/db/migration_integrity.py`) is graph-based (single head, known revisions), not hash-based, so editing 0061 would be technically possible. The design still leaves 0061 unchanged (section 7.3). No other privileged SQL exists in `alembic/` or `app/`; `pg_terminate_backend` appears only in Docker-side release scripts (`scripts/release/restore.sh:127`, `scripts/release/rename-catalog-gdc-test-to-datarelay.sh:65`).
7. **The production check requires a Docker-only secret.** `app/production_security.py` requires `GDC_PROXY_RELOAD_TOKEN` (in `_JWT_SECRET_FIELDS`), which only the Docker reload sidecar uses.
8. **Build identity hashes Docker files.** `app/build_identity.py` `_BUILD_DIGEST_PATHS` includes `docker/Dockerfile.api`, and the live digest is recomputed at runtime (`app/main.py:313-318`). A native release tree must contain the same digest inputs or live and baked digests differ.
9. **Relative paths resolve against the working directory.** `GDC_PLUGINS_DIR` (`app/config.py:34`), the TLS paths (`:104-105`), `GDC_NGINX_CONF_PATH` (`:112`), `_resolve_conf_path` in `app/platform_admin/nginx_runtime.py`, `_tls_paths` in `app/platform_admin/router.py:293-300` and `GDC_BACKUP_TEMP_DIRS` (`app/platform_admin/cleanup_service.py:48-49`) are relative. `app/db/partition_archive.py:162` hard-codes `/var/lib/gdc/archive`.
10. **Health endpoints** are `/health/live` (`app/main.py:365`) and `/health`, `/health/ready` (`:372-378`).
11. **The default Docker installer compose is the development-validation stack** (`scripts/release/install.sh:20`, `docker-compose.platform.yml`).
12. **The development host used for this design has the PostgreSQL 16 client only** (no server, no `postgresql-common`). Server-side behaviour must be proven in CI (section 13), not on that host.

## 3. Native / Docker split (D7)

A new setting selects the deployment mode:

```
GDC_DEPLOYMENT_MODE = "docker" | "native"     (default "docker", validated; unknown values fail startup)
```

The default keeps every existing Docker install byte-for-byte unchanged. The native installer writes `GDC_DEPLOYMENT_MODE=native` into the env file. Docker-coupled product code is handled as follows:

| Code | Docker mode | Native mode |
|---|---|---|
| `app/platform_admin/network_config.py:26-35` `REVERSE_PROXY_RECREATE_COMMAND`, `apply_reverse_proxy_recreate` (`:198-244`) | unchanged | not called; apply goes through the nginx apply helper (section 8.4) |
| `network_config.update_platform_env_ports` / `PLATFORM_ENV_PATH` | unchanged | not called; the root helper updates the env file |
| `network_config.RESERVED_PLATFORM_PORTS` | unchanged | adds the native API port and PostgreSQL port read from settings |
| `app/platform_admin/nginx_runtime.py` `render_nginx_site_conf` | output byte-identical to today | product-prefixed `map`, no `resolver 127.0.0.11` (`:94`), no `default_server` (`:100-120`), configurable `server_name` and listen ports |
| `nginx_runtime.reload_proxy_via_http` (`:157-176`), `apply_nginx_runtime` (`:178-246`) | unchanged | replaced by the request/result protocol |
| `app/platform_admin/router.py` `PUT /network-settings` (`:452-489`), `POST /network-settings/apply` (`:492-536`), HTTPS settings PUT (`:593`, apply at `:654`) | unchanged | dispatch to the native protocol |
| `app/platform_admin/schemas.py:69` `NetworkSettingsRead.restart_command` | unchanged | native text; new additive field `deployment_mode` |
| `app/production_security.py` `GDC_PROXY_RELOAD_TOKEN` requirement | unchanged | not required |
| `app/database_url_resolution.py` container detection | unchanged | unchanged (returns `production_unchanged` off-container) |
| Frontend network/maintenance copy (`frontend/src/components/settings/admin-network-settings-page.tsx:258,326,377-378,453,488`, `frontend/src/components/settings/admin-maintenance-center.tsx:548`, `frontend/src/api/gdcAdmin.ts:61-63`) | unchanged | mode-dependent copy driven by `deployment_mode` |

The mode check lives in one small module, `app/platform_admin/deployment_mode.py` (`get_deployment_mode() -> Literal["docker","native"]`), so that no other module reads the raw setting.

## 4. Roadmap items

The 20 active items keep the numbering of the research report and are executed in that order (D1). Items 3, 4, 5 and 8 may run in parallel. Each item lists its decision, the files, the tests and acceptance criteria. "Phase" groups items into reviewable pull requests (section 15).

### Item 1 — Native decision record and documentation (Phase 0)

- **Decision:** this document plus the dated Master WBS amendment "OWNER-DIRECTED NATIVE LINUX INSTALL PROGRAM — 2026-12-12" are the decision record. No separate ADR file.
- **Files:** `docs/architecture/native-linux-install.md` (new), `docs/source-of-truth/MASTER-WBS-Version-1.2.1-FINAL.txt` (amendment), `docs/source-of-truth/README.md`, `docs/architecture/source-of-truth-index.md`, `docs/README.md`, banners in `docs/deployment/{install-guide,upgrade-guide,https-reverse-proxy,backup-restore,offline-install,offline-install-validation}.md`.
- **Tests:** `DOC-SOT-INTEGRITY` (`scripts/docs/validate-source-of-truth.py`).
- **Acceptance:** validators pass; the amendment states DESIGNED / PENDING IMPLEMENTATION and NOT MERGED, NOT DEPLOYED, NOT RELEASED.

### Item 2 — Supported matrix

- **Decision:** section 1. The matrix is enforced in code by `scripts/native-install/lib/preflight.sh` (reads `/etc/os-release` `ID=ubuntu`, `VERSION_ID="24.04"`, `uname -m` = `x86_64`, `systemctl --version`, `python3.12 --version`).
- **Tests:** `tests/test_native_install_preflight_contract.py` with fake `os-release` files: 24.04/x86_64 accepted; 22.04, Debian 12, aarch64 refused with exit 3 and no change on disk.
- **Acceptance:** preflight output lists every check with PASS/FAIL; any FAIL exits 3 before the first write.

### Item 3 — Locked Python dependencies

- **Decision:**
  - New `requirements/runtime.in` = `requirements.txt` minus `pytest` (the app never imports it), minus the duplicate `packaging`, minus `./native/crates/drc-py` and minus the vendored PF-9 wheel path.
  - `requirements/runtime.lock.txt` is compiled with pip-tools (version pinned in the CI job) `pip-compile --generate-hashes --strip-extras` on Ubuntu 24.04 with CPython 3.12 x86_64.
  - The bundle builder appends hash lines for the two first-party wheels (`datarelay_dataplane`, `datarelay_onprem_security`) into the bundle's copy of the lock.
  - Install command (native only): `venv/bin/pip install --no-index --find-links wheelhouse --only-binary=:all: --require-hashes -r runtime.lock.txt`.
  - `requirements.txt` stays as it is for Docker and development (D3).
- **Files:** `requirements/runtime.in`, `requirements/runtime.lock.txt`, `scripts/native-install/build/compile-lock.sh`.
- **Tests:** `tests/test_requirements_lock_drift.py` — every top-level name in `requirements.txt` (except `pytest`, the path entries and duplicates) is in `runtime.in` and vice versa; every lock line is pinned `==` with at least one `--hash=sha256:`.
- **Acceptance:** a wheelhouse built from the lock installs offline with `--require-hashes`; `pip check` passes in the resulting venv. If any dependency has no binary wheel, the CI job builds it from its hashed sdist once, and the bundle records the built wheel's hash; the job fails if an unrecorded sdist appears.

### Item 4 — Release-grade Rust wheel

- **Decision:** build `datarelay_dataplane` with `maturin build --release --locked --compatibility manylinux_2_34` on `ubuntu-24.04` runners, using the existing `scripts/native/build-wheel.sh` (add a `--compatibility` pass-through), then `auditwheel show` to confirm the tag and that no shared library outside the manylinux policy is linked, then `build-wheel.sh --smoke` in a clean venv. The research host produced `manylinux_2_34_x86_64` by default; the flag makes that explicit and reproducible. The Docker builder stage is unchanged (the `python:3.12-slim-bookworm` runtime has glibc 2.36, which also loads a `_2_34` wheel).
- **Files:** `scripts/native/build-wheel.sh`, `.github/workflows/native-dataplane.yml` (wheel job, lines 46-80: add `auditwheel show` and publish `*.whl.sha256`).
- **Tests:** extend `tests/test_native_dataplane_build_contract.py`: the release build passes `--compatibility manylinux_2_34`; the workflow runs `auditwheel show`; `RUST-NATIVE-DATAPLANE-PACKAGING` invariants add "the native release wheel is manylinux_2_34_x86_64 with a SHA256 sidecar".
- **Acceptance:** the CI artifact wheel installs and passes `--smoke` on a stock Ubuntu 24.04 venv; its tag is `cp312-abi3-manylinux_2_34_x86_64`.

### Item 5 — Frontend dist artefact

- **Decision:** a CI job builds `frontend/dist` with the `Dockerfile.frontend` environment (`VITE_OSS_RELEASE_MODE=true`, `VITE_AI_GATEWAY_FOUNDATION=false`), `npm ci` with the existing npmrc secret available only in CI, and publishes `datarelay-control-frontend-<version>.tar.gz` plus `.sha256`. Target hosts never run npm. A local developer can produce the same dist with `docker build -f docker/Dockerfile.frontend --target fe` and `docker create`/`docker cp` (Docker as build infrastructure).
- **Files:** `scripts/native-install/build/build-frontend-dist.sh`, new job in `.github/workflows/frontend-tests.yml` or a new `native-install.yml` (section 13).
- **Tests:** `tests/test_native_bundle_contract.py::test_frontend_dist_env_matches_dockerfile_frontend` parses both files and compares the VITE values.
- **Acceptance:** the tarball contains `index.html` and `assets/`; serving it from the API (`app/main.py:381,421-424,438`) renders the login page in the E2E browser run.

### Item 6 — Filesystem layout and configuration

- **Decision:** section 5. Every path the product writes is an absolute setting in the env file. Changes to code:
  - `app/db/partition_archive.py:162`: replace the hard-coded `/var/lib/gdc/archive` with a new setting `GDC_PARTITION_ARCHIVE_DIR` (default `/var/lib/gdc/archive`, so Docker behaviour is unchanged; native sets `/var/lib/datarelay-control/archive`).
  - No other default changes; the installer sets absolute values for `GDC_PLUGINS_DIR`, `GDC_TLS_CERT_PATH`, `GDC_TLS_KEY_PATH`, `GDC_NGINX_TLS_CERT_CONTAINER_PATH`, `GDC_NGINX_TLS_KEY_CONTAINER_PATH` (same values as the TLS paths, because there is no container), `GDC_NGINX_CONF_PATH`, `GDC_BACKUP_TEMP_DIRS`, `GDC_STREAM_RUN_LOCK_DIR`, `GDC_RUNTIME_DIR`, `GDC_PLATFORM_ENV_PATH`.
- **Files:** `app/config.py`, `app/db/partition_archive.py`, `packaging/native/env/datarelay-control.env.template`, `packaging/native/tmpfiles/datarelay-control.conf`.
- **Tests:** `tests/test_native_install_layout_contract.py` — the env template sets every path key to an absolute path under the layout in section 5; no key in the template is relative; the unit-owned keys (section 8.1) are absent from the template. `tests/test_partition_archive.py` (extend) — the archive path follows the setting.
- **Acceptance:** with `WorkingDirectory=` changed to `/` in a test unit, the product still starts and writes only under `/var/lib/datarelay-control` and `/run/datarelay-control`.

### Item 7 — Secrets bootstrap and the salt fix

- **Decision:** section 6. Extract the Python block of `bootstrap_env_secrets` (`scripts/release/install.sh:686-828`) into `scripts/release/bootstrap_env_secrets.py`, used by the Docker installer, the Docker upgrade, the offline installer and the native installer. Add the salt to it.
- **Files:** `scripts/release/bootstrap_env_secrets.py` (new), `scripts/release/install.sh` (call the script), `scripts/release/upgrade.sh` (legacy salt step), `scripts/offline/templates/scripts/install-offline.sh:171-174`, `scripts/offline/templates/.env.production.template`, `deploy/docker-compose.https.yml`, `deploy/docker-compose.offline.yml`, `docker-compose.platform.yml`, `app/config.py`, `app/production_security.py`.
- **Tests:** extend `tests/test_production_security_fail_closed.py` (placeholder, empty and short salts are rejected in production; the placeholder is accepted only with `GDC_PROTECTION_HASH_SALT_LEGACY_ACCEPTED=true`; development is unaffected); extend `tests/test_release_install_bootstrap_contract.py` (a fresh env file gets a 64-character URL-safe salt; an existing env file without the key gets the legacy pair; an existing salt is never changed); `tests/test_compose_proxy_trust_contract.py` style test that all three compose files pass both keys to the API and scheduler services; a protection regression test that the HMAC key and vault fingerprints for a fixed salt are unchanged.
- **Acceptance:** section 6.5.

### Item 8 — PostgreSQL provisioning and the superuser fix

- **Decision:** section 7.
- **Files:** `scripts/native-install/lib/postgres.sh`, `packaging/native/postgres/{drcontrol.conf,createcluster-no-main.conf}`.
- **Tests:** `e2e/native-install/` scenario `pg-nonsuperuser` (section 13): on a real PostgreSQL 16, a LOGIN role without SUPERUSER/CREATEDB/CREATEROLE that owns the database runs `alembic upgrade head` from an empty database to head after the installer pre-created the extension; the same run *without* pre-creation fails at 0061 (proves the test is meaningful). `tests/test_native_pg_provision_contract.py` checks the generated SQL and `pg_hba` lines with a fake `psql`.
- **Acceptance:** `SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname = 'datarelay_control'` returns `f,f,f`; maintenance health reports `pg_stat_statements` preloaded and installed; no other cluster's files or ports change (snapshot diff).

### Item 9 — systemd units

- **Decision:** section 8.
- **Files:** `packaging/native/systemd/datarelay-control-{api,scheduler,migrate,nginx-apply}.service`, `datarelay-control-nginx-apply.path`, `datarelay-control.target`, `packaging/native/libexec/datarelay-control-wait-health`.
- **Tests:** `tests/test_native_install_layout_contract.py` parses the units: required hardening keys present; `--no-proxy-headers` and `--host 127.0.0.1` in the API command; `GDC_ENABLE_IN_PROCESS_SCHEDULER=false` in the API unit; no secret values in any unit; `EnvironmentFile=` points at the env file. CI runs `systemd-analyze verify` and `systemd-analyze security` (exposure score recorded, not gated).
- **Acceptance:** after install, `systemctl is-active` is `active` for api and scheduler and `inactive` (exited 0) for migrate; exactly one process imports `app.scheduler.standalone` and no API worker starts the in-process scheduler (E2E checks the log line and process list).

### Item 10 — Native nginx and product operations

- **Decision:** sections 3 and 9.
- **Files:** `app/platform_admin/deployment_mode.py` (new), `app/platform_admin/nginx_runtime.py`, `app/platform_admin/network_config.py`, `app/platform_admin/router.py`, `app/platform_admin/schemas.py`, `app/platform_admin/native_nginx_apply.py` (new; API side of the protocol), `app/platform_admin/native_nginx_helper.py` (new; root side, `python -m`), `app/config.py` (`GDC_DEPLOYMENT_MODE`, `GDC_NGINX_SERVER_NAME`, `GDC_NATIVE_NGINX_REQUEST_DIR`), `app/production_security.py`, frontend files listed in section 3.
- **Tests:** `tests/test_nginx_runtime.py` — Docker output for the existing fixtures is byte-identical (golden files captured before the change); native output has no `resolver`, no `default_server`, the prefixed map, the configured ports and `server_name`. New `tests/test_native_nginx_apply_protocol.py` — request schema (exact keys, 4 KiB cap, port range, reserved ports, booleans), helper rejects symlinks, unknown keys and oversized files, TLS failure falls back to HTTP, any other `nginx -t` failure restores the previous drop-in, result file written atomically. `tests/test_network_settings.py` and `tests/test_admin_settings_api.py` gain native-mode cases; the Docker cases stay. Frontend: `frontend/src/App.test.tsx` and `frontend/src/components/settings/admin-network-settings-page.test.tsx` keep the Docker fixtures and add native fixtures.
- **Acceptance:** in native E2E an administrator changes the HTTPS port and toggles HTTP→HTTPS redirect in the UI; the new listener answers, the old one is gone, `nginx -t` passes, other nginx sites still answer, and the audit log records the action.

### Item 11 — Native installer

- **Decision:** section 10.
- **Files:** `scripts/native-install/{preflight,install}.sh`, `scripts/native-install/lib/*.sh`.
- **Tests:** `tests/test_native_installer_contract.py` (shellcheck clean; `--help` exit 0; unknown flag exit 2; preflight failure exit 3 with no writes, using a fake root); E2E scenarios `fresh` and `alongside`.
- **Acceptance:** section 10.5.

### Item 12 — Native upgrade and rollback

- **Decision:** section 11.
- **Files:** `scripts/native-install/{upgrade,rollback}.sh`.
- **Tests:** E2E `upgrade-n-1`, `upgrade-failure-autorollback` (fault injection: a migration that fails in a test-only bundle), `rollback`.
- **Acceptance:** section 11.4.

### Item 13 — Backup and restore

- **Decision:** section 11.3. The native pair reuses the safety semantics of `scripts/ops/backup-postgres.sh` and `scripts/ops/restore-postgres.sh` (umask 077, `pg_dump -Fc`, lock directory, no overwrite, 0600, `.sha256` sidecar, confirmation variable, symlink rejection, digest verification, pre-restore backup). The Docker release scripts (`scripts/release/backup-before-upgrade.sh`, `scripts/release/restore.sh`) stay for Docker.
- **Files:** `scripts/native-install/{backup,restore}.sh`; `scripts/ops/backup-postgres.sh` and `restore-postgres.sh` are called, not copied.
- **Tests:** retarget the reusable invariants of `tests/test_macro_c_offline_release_safety.py` to the native scripts in a new `tests/test_native_backup_restore_contract.py`; E2E `backup-restore` (row counts and a delivery run after restore).
- **Acceptance:** a restore into the dedicated cluster as a non-superuser-owned database succeeds with `--exit-on-error --single-transaction`; the product starts and the restored streams run.

### Item 14 — Ops and admin scripts

- **Decision:** add a native mode to the scripts that today assume Compose, selected by detecting `/etc/datarelay-control/datarelay-control.env` or an explicit `--native`:
  - `scripts/admin/reset-admin-password.sh` → runs `python -m app.db.seed` (reset mode) in `/opt/datarelay-control/current/venv` as the service user with the env file loaded.
  - `scripts/ops/validate-migrations.sh` → `--host-only` already exists; document the native invocation.
  - `scripts/ops/check-runtime-source-parity.sh` → compares `BUILD_IDENTITY.json` on disk with `/health` build identity of the running API.
  - The native release ships `scripts/native-install/datarelay-control-ctl` as a thin wrapper (`status`, `logs`, `reset-admin-password`, `validate-migrations`, `parity`). It adds no new product function.
- **Tests:** extend the existing script contract tests with native-mode cases using fake binaries.
- **Acceptance:** each command works on the native E2E host and prints no secrets.

### Item 15 — Build identity

- **Decision:** the bundle builder writes `app/BUILD_IDENTITY.json` with `app.build_identity.write_build_identity` / `compute_build_source_digest`, matching the Docker logic (`docker/Dockerfile.api:89-160`). The release tree contains every path in `_BUILD_DIGEST_PATHS` (`app`, `alembic`, `alembic.ini`, `requirements.txt`, `native`, `docker/Dockerfile.api`), so live digest == baked digest. `docker/Dockerfile.api` is shipped in the native tree only as a digest input. `_BUILD_DIGEST_PATHS` is not changed, so Docker identities stay comparable.
- **Tests:** `tests/test_native_bundle_contract.py::test_release_tree_digest_matches_baked`.
- **Acceptance:** `/health` on the installed instance reports matching live and baked digests and the bundle version.

### Item 16 — Air-gapped bundle

- **Decision:** section 12.
- **Files:** `scripts/native-install/build/build-native-bundle.sh`, `scripts/native-install/build/collect-noble-debs.sh`, `scripts/release/sign-native-bundle.py` (new signer; the private key is supplied only from a CI secret file and never stored in the repository), `scripts/native-install/verify-native-bundle.sh`.
- **Tests:** `tests/test_native_bundle_contract.py` (manifest fields exactly match the PF-12C schema; the archive contains the required tree; SHA256SUMS cover every file; the bootstrap verifier rejects a modified archive, a wrong key fingerprint and a symlinked key); PF-12C scenarios (`.engineering/tests.yaml:382-410`) run against a native bundle; E2E `offline`.
- **Acceptance:** section 12.4.

### Item 17 — SBOM and licences

- **Decision:** three inventories in the bundle under `sbom/`: Rust (existing `scripts/native/license-inventory.py`), Python (CycloneDX JSON generated from the hashed lock with a pinned `cyclonedx-bom`, plus `pip-licenses` output from the built venv), npm (CycloneDX from `frontend/package-lock.json`), and `debs.txt` (package, version, SHA256, source package, copyright file path). `.engineering/release.yaml` `sbom_required` becomes `true` for native release builds once all three exist.
- **Tests:** `tests/test_native_bundle_contract.py::test_sbom_present_and_covers_lock` — every lock entry appears in the Python SBOM.
- **Acceptance:** the bundle build fails if an inventory is missing or a licence is unknown (same rule as the Rust inventory `--check`).

### Item 18 — Uninstall

- **Decision:** section 11.5.
- **Files:** `scripts/native-install/uninstall.sh`.
- **Tests:** E2E `uninstall` and `uninstall-purge`; the alongside snapshot (section 13.2) must be identical before install and after purge.
- **Acceptance:** section 11.5.

### Item 19 — CI and real-host E2E

- **Decision:** section 13.
- **Files:** `.github/workflows/native-install.yml` (new), `e2e/native-install/` (new harness), `e2e/native-runtime/run-native-runtime-e2e.sh` (add an attach mode), `.engineering/tests.yaml` (new scenarios), `.engineering/release.yaml` (native smoke), `.engineering/project.yaml` (native upgrade/rollback commands next to the Docker ones; platform `linux-native`).
- **Acceptance:** all scenarios in section 13 pass on one commit; results are recorded with logs and numbers, not as a bare PASS.

### Item 20 — Test and documentation migration

- **Decision:** section 16 lists every test to keep, retarget or add. Documentation:
  - New `docs/deployment/native-install-guide.md`, `native-upgrade-rollback.md`, `native-backup-restore.md`, `native-offline-install.md`, `native-nginx.md` (operator docs derived from this design).
  - Current native operator documentation describes only the supported native deployment path.
- **Acceptance:** `DOC-SOT-INTEGRITY` passes; every operator command in the native docs is executed by the E2E harness (the harness reads the commands from the docs' fenced blocks marked `native-e2e`).

## 5. Filesystem layout, user and naming

Names are product-specific to avoid any clash with other software on the host.

| Path | Owner : group | Mode | Content |
|---|---|---|---|
| `/opt/datarelay-control/releases/<version>/` | root:root | 0755 (files 0644/0755) | One immutable release tree (below) |
| `/opt/datarelay-control/current` | root:root | symlink | Points to the active release; switched atomically (`ln -sfn` to a temp name + `mv -T`) |
| `/etc/datarelay-control/datarelay-control.env` | root:datarelay-control | 0640 | All configuration and secrets |
| `/etc/datarelay-control/env.d/` | root:root | 0750 | Previous env copies made by upgrade (`datarelay-control.env.<timestamp>`, 0600) |
| `/var/lib/datarelay-control/` | datarelay-control:datarelay-control | 0750 | State root |
| `/var/lib/datarelay-control/{plugins,archive,backup-temp}` | datarelay-control | 0750 | Product state |
| `/var/lib/datarelay-control/tls/` | datarelay-control | 0700; key 0600 | `server.crt`, `server.key`, `backups/` (cert_service) |
| `/var/lib/datarelay-control/nginx/{requests,results}` | datarelay-control | 0750 | nginx apply protocol (section 9.4) |
| `/var/lib/datarelay-control/backups/` | root:root | 0700 | Database dumps (service user cannot read) |
| `/var/lib/datarelay-control/install-state.json` | root:root | 0600 | Install state (section 10.4) |
| `/run/datarelay-control/{locks,runtime,tmp}` | datarelay-control | 0750 | tmpfiles.d; shared by api and scheduler |
| `/var/lib/datarelay-control-logs/` | root:root | 0750 | Installer and lifecycle logs (services log to journald) |
| `/etc/nginx/conf.d/datarelay-control.conf` | root:root | 0644 | The only nginx file the product writes |
| `/etc/systemd/system/datarelay-control-*` | root:root | 0644 | Units, copied from the release |
| `/etc/tmpfiles.d/datarelay-control.conf` | root:root | 0644 | Runtime directories |

System user and group: `datarelay-control` (`useradd --system --home-dir /var/lib/datarelay-control --shell /usr/sbin/nologin`). PostgreSQL role and database: `datarelay_control` / `datarelay_control`. Dedicated cluster: `16/drcontrol` (cluster names cannot contain a hyphen).

Release tree (`/opt/datarelay-control/releases/<version>/`) mirrors the repository root so that relative imports, `alembic.ini` and build identity keep working:

```
app/  (with BUILD_IDENTITY.json)    alembic/   alembic.ini   requirements.txt
native/ (sources, no target/)       docker/Dockerfile.api      (digest input only)
frontend/dist/                      venv/                      native-install/  (lifecycle scripts)
packaging/native/                   VERSION                    SHA256SUMS
scripts/release/bootstrap_env_secrets.py (shared env parser and writer)
```

Excluded: `tests/`, `.env`, `frontend/node_modules`, `native/target`, any `__pycache__`. The venv is created inside the release with `python3.12 -m venv` (symlinks to the system interpreter, which is a supported prerequisite).

Why releases instead of in-place updates: the previous release stays intact for rollback and the switch is a single atomic rename.

## 6. Protection salt fix (D8)

### 6.1 Rule

In production (`APP_ENV=production`), `GDC_PROTECTION_HASH_SALT` must be non-empty, at least 32 characters (`MIN_PRODUCTION_SECRET_LENGTH`) and not a known placeholder. `change-me-protection-salt` is added to `KNOWN_INSECURE_SECRETS` in `app/production_security.py`. The single exception is the legacy flag below. Startup fails closed with a message that names the setting and the upgrade command. `GDC_IDENTITY_VAULT_HASH_SALT` keeps its fallback to the protection salt (`app/protection/identity_vault.py:30-44`).

### 6.2 New installs

`bootstrap_env_secrets.py` generates `GDC_PROTECTION_HASH_SALT = secrets.token_urlsafe(48)` (64 characters) when the env file is new. Both the Docker installer and the native installer get it. The vault salt is left unset, as today.

### 6.3 Docker compose (security exception to the freeze)

`deploy/docker-compose.https.yml`, `deploy/docker-compose.offline.yml` and `docker-compose.platform.yml` pass to the API and scheduler services:

```yaml
GDC_PROTECTION_HASH_SALT: ${GDC_PROTECTION_HASH_SALT:-change-me-protection-salt}
GDC_PROTECTION_HASH_SALT_LEGACY_ACCEPTED: ${GDC_PROTECTION_HASH_SALT_LEGACY_ACCEPTED:-false}
```

The default equals today's effective value, so the compose change alone never changes a hash. Combined with 6.1, a production Docker install that has neither key fails closed at startup until the upgrade step below runs, instead of silently keeping the placeholder. This is the only behaviour change to frozen Docker paths in the program, and it is made because it is a security defect.

### 6.4 Existing installs (Docker and native upgrades)

Changing the salt changes every protection HMAC output (`app/protection/engine.py:63-67`, key = `"<stream_id>:" + salt`) and every persisted identity-vault fingerprint, so existing lookups break. Therefore:

- The upgrade step (Docker `scripts/release/upgrade.sh`, the offline installer on an existing env, native `upgrade.sh`) checks the env file. If `GDC_PROTECTION_HASH_SALT` is absent it writes, with a backup of the env file first:
  ```
  GDC_PROTECTION_HASH_SALT=change-me-protection-salt
  GDC_PROTECTION_HASH_SALT_LEGACY_ACCEPTED=true
  ```
  and prints a warning that the install uses the legacy salt.
- A salt that is present is never changed, by any script.
- The flag is accepted only together with exactly that placeholder value; with any other value it is ignored.
- Rotation is out of scope. The operator documentation explains the consequence: rotating changes HMAC outputs seen by destinations and invalidates vault fingerprints; it needs a separate owner decision and a migration design.

### 6.5 Acceptance

- Production start with an empty, short or placeholder salt fails; with the legacy pair it starts and logs one warning per process.
- A fresh native or Docker install has a 64-character salt; an upgraded legacy install has the legacy pair; the protected output of a fixed test event is identical before and after the upgrade.
- Development and test environments are unaffected.

## 7. PostgreSQL 16 (D5, D8)

### 7.1 Modes

| Mode | When | Who owns the server |
|---|---|---|
| Dedicated (default) | No `--database-url` | The installer creates cluster `16/drcontrol` with `pg_createcluster`, managed by `postgresql@16-drcontrol.service` |
| External | `--database-url postgresql://...` | The operator/DBA; server must be 16.x |

The installer never modifies another cluster, never edits `/etc/postgresql/16/main/*` or any other cluster's files, and never stops or restarts another cluster.

### 7.2 Dedicated cluster

1. If `postgresql-16` is not installed: write `/etc/postgresql-common/createcluster.d/00-datarelay-control-no-main.conf` with `create_main_cluster = false` *before* installing packages, and a temporary `/usr/sbin/policy-rc.d` (exit 101) so no service starts during `dpkg`; remove both afterwards (recorded in install state). This prevents the package from creating and starting a `16/main` cluster that would take port 5432/5433. If a `policy-rc.d` already exists, the installer refuses with exit 3 rather than overwrite it.
2. Port: `--pg-port`, default `55433` (Docker local installs use host port 55432). Preflight refuses a port that is listening (`ss -Hltn`) or used by another cluster (`pg_lsclusters`).
3. `pg_createcluster 16 drcontrol -p <port> --start-conf=auto -- --auth-local=peer --auth-host=scram-sha-256`.
4. Drop-in `/etc/postgresql/16/drcontrol/conf.d/datarelay-control.conf`:
   ```
   listen_addresses = '127.0.0.1'
   shared_preload_libraries = 'pg_stat_statements'
   pg_stat_statements.track = all
   password_encryption = scram-sha-256
   ```
   (matching the platform compose settings, `docker-compose.platform.yml:42-47`).
5. `pg_hba.conf` of this cluster is replaced by:
   ```
   local   all                 postgres                         peer
   host    datarelay_control   datarelay_control  127.0.0.1/32  scram-sha-256
   ```
6. Start `postgresql@16-drcontrol`. As the `postgres` OS user (`runuser -u postgres -- psql -p <port>`):
   ```sql
   CREATE ROLE datarelay_control LOGIN PASSWORD '<generated>' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
   CREATE DATABASE datarelay_control OWNER datarelay_control ENCODING 'UTF8' TEMPLATE template0;
   \c datarelay_control
   CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
   ```
   The password is passed through `PGPASSWORD`-free means: the SQL is fed on stdin from a 0600 temp file, never on argv. The database owner owns the `public` schema implicitly in PostgreSQL 15+ (`pg_database_owner`), so the app role can create its tables.
7. `DATABASE_URL=postgresql://datarelay_control:<password>@127.0.0.1:<port>/datarelay_control` goes into the env file.

### 7.3 Superuser fix

The installer creates `pg_stat_statements` as the superuser *before* Alembic runs (step 6). Migration 0061 then runs `CREATE EXTENSION IF NOT EXISTS`, which returns early without a privilege check. Migration 0061 and the Alembic history stay unchanged, so Docker installs (where the app role is a superuser) and native installs share one migration graph. Rejected alternatives: editing 0061 to be conditional (changes a shipped migration for all installs) and granting superuser to the app role (the defect being fixed).

The app role sees statistics of its own statements only, which covers every statement the product runs. `pg_stat_statements_reset()` is not used by the product.

### 7.4 External mode

Preflight connects with the given URL and requires: `server_version_num` in `[160000, 170000)`; the role is not a superuser (warning, not failure, if it is); `pg_stat_statements` already exists in the database, otherwise exit 3 with the exact SQL for the DBA; the database is empty on install (no tables in `public`) unless `--reuse-database` is given together with a matching `alembic_version`. `shared_preload_libraries` is not required; maintenance health already warns when it is missing (`app/platform_admin/maintenance_health.py:701-750`).

## 8. Process model and systemd (D6)

### 8.1 Units

| Unit | Type | Runs | User |
|---|---|---|---|
| `datarelay-control-api.service` | simple | `venv/bin/uvicorn app.main:app --host 127.0.0.1 --port ${GDC_UPSTREAM_API_PORT} --workers ${GDC_UVICORN_WORKERS} --no-proxy-headers` | datarelay-control |
| `datarelay-control-scheduler.service` | simple | `venv/bin/python -m app.scheduler.standalone` | datarelay-control |
| `datarelay-control-migrate.service` | oneshot | `venv/bin/alembic upgrade head`, then `venv/bin/python -m app.db.seed --platform-admin-only` | datarelay-control |
| `datarelay-control-nginx-apply.path` | path | `DirectoryNotEmpty=/var/lib/datarelay-control/nginx/requests` | — |
| `datarelay-control-nginx-apply.service` | oneshot | `/opt/datarelay-control/current/venv/bin/python -m app.platform_admin.native_nginx_helper apply` | root |
| `datarelay-control.target` | target | Wants api, scheduler, nginx-apply.path | — |

Process model: one API service with `GDC_UVICORN_WORKERS` workers (default 2, as the platform compose) and exactly one standalone scheduler. The API unit sets `Environment=GDC_ENABLE_IN_PROCESS_SCHEDULER=false`. The scheduler unit sets `Environment=GDC_DB_POOL_SIZE=8 GDC_DB_MAX_OVERFLOW=8 MALLOC_ARENA_MAX=2` (from the platform compose). Because `EnvironmentFile=` overrides `Environment=` when both define a key, the installer and the env loader refuse an env file that defines any unit-owned key.

Native API port: `GDC_UPSTREAM_API_PORT=18000` by default (avoids the commonly used 8000); `GDC_UPSTREAM_UI_HOST=127.0.0.1`, `GDC_UPSTREAM_UI_PORT=18000`, because uvicorn serves the built UI (`app/main.py:381,421-424,438`); no separate UI server.

The base units have network-online dependencies only; dedicated installs add the dedicated-postgres.conf drop-in to API, scheduler and migration. External mode must not add a local PostgreSQL dependency. The nginx watcher is staged but intentionally absent from the runtime target until the native apply protocol is implemented and qualified. The migrate unit is not pulled in by the API unit. Lifecycle scripts start it explicitly after the mandatory backup and check its result; this keeps migrations from running on a plain service restart.

### 8.2 Common unit settings

```
WorkingDirectory=/opt/datarelay-control/current
EnvironmentFile=/etc/datarelay-control/datarelay-control.env
Restart=on-failure          (api, scheduler)
RestartSec=5
StartLimitIntervalSec=300
StartLimitBurst=5
After=network-online.target postgresql@16-drcontrol.service   (dedicated mode; Wants= the same)
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/datarelay-control /run/datarelay-control
InaccessiblePaths=/var/lib/datarelay-control/backups /var/lib/datarelay-control/install-state.json
PrivateTmp=yes
ProtectHome=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes
RestrictRealtime=yes
RestrictNamespaces=yes
SystemCallArchitectures=native
CapabilityBoundingSet=
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
UMask=0027
```

Deliberately not set: `MemoryDenyWriteExecute` (cffi/libffi closures used by `cryptography` and others can need W+X pages) and `ProtectProc=invisible` (psutil-based maintenance views read `/proc`). The API unit has `TimeoutStartSec=120` and `ExecStartPost=/opt/datarelay-control/current/packaging/native/libexec/datarelay-control-wait-health http://127.0.0.1:${GDC_UPSTREAM_API_PORT}/health/live 110` (Python stdlib only), so `systemctl start` returns only when the API answers. Each application unit validates the native environment before startup, rejecting unit-owned assignments and invalid port/worker counts. The nginx-apply service has its own narrower set (`ProtectSystem=full`, `ReadWritePaths=/etc/nginx/conf.d /etc/datarelay-control /var/lib/datarelay-control/nginx`, no network families except `AF_UNIX`).

### 8.3 Runtime directories

`/etc/tmpfiles.d/datarelay-control.conf`:

```
d /run/datarelay-control          0750 datarelay-control datarelay-control -
d /run/datarelay-control/locks    0750 datarelay-control datarelay-control -
d /run/datarelay-control/runtime  0750 datarelay-control datarelay-control -
d /run/datarelay-control/tmp      0700 datarelay-control datarelay-control -
```

tmpfiles.d is used instead of `RuntimeDirectory=` because two units share the directory and a per-unit runtime directory is removed when that unit stops. The env file sets `GDC_STREAM_RUN_LOCK_DIR=/run/datarelay-control/locks` and `GDC_RUNTIME_DIR=/run/datarelay-control/runtime` (section 2, facts 1 and 2). The env template also sets `TMPDIR=/run/datarelay-control/tmp` so temporary SSH material and remote-file polling spools stay in the product runtime tree. The catalog epoch publisher preserves the permissions of an explicitly provisioned runtime directory.

Logs go to journald (`journalctl -u 'datarelay-control-*'`).

## 9. nginx without conflicts (D5)

### 9.1 What the product touches

- Writes exactly one file, `/etc/nginx/conf.d/datarelay-control.conf`, root-owned. Never edits `nginx.conf`, `sites-*` or another `conf.d` file.
- Exception: when this installer itself installed the `nginx` package, it removes the package's `sites-enabled/default` symlink before nginx first starts (recorded in install state and restored on purge).
- Reloads nginx only with `systemctl reload nginx` after `nginx -t` passes.

### 9.2 Preflight

1. If nginx is installed it must be active, and `nginx -t` must pass *before* any change (the product never takes the blame for a broken existing config). Otherwise exit 3.
2. `nginx -T` must show `include /etc/nginx/conf.d/*.conf;` inside `http {}`.
3. Ports: `--http-port`, `--https-port`, defaults `18080`/`18443` (same as the current `app/config.py` defaults), and `--server-name` (default `_`). For each port: if no process listens, it is free. If nginx itself listens on it, sharing is allowed only with a specific `--server-name`, and after writing the drop-in `nginx -t` must not print "conflicting server name"; otherwise the drop-in is removed and the installer exits 3. If any other process listens, exit 3.
4. Ports in `RESERVED_PLATFORM_PORTS` plus the native API and PostgreSQL ports are refused.

### 9.3 Rendered drop-in (native mode)

```nginx
map $http_upgrade $datarelay_control_connection_upgrade { default upgrade; '' close; }
server {
    listen <https_port> ssl;  listen [::]:<https_port> ssl;
    server_name <server_name>;
    ssl_certificate     /var/lib/datarelay-control/tls/server.crt;
    ssl_certificate_key /var/lib/datarelay-control/tls/server.key;
    # locations /api/, /health, /assets/, / proxied to 127.0.0.1:<api_port>
    # (same location set and headers as today's renderer)
}
server {
    listen <http_port>;  listen [::]:<http_port>;
    server_name <server_name>;
    return 308 https://$host:<https_port>$request_uri;   # when redirect is enabled
}
```

No `resolver` (the upstream is an IP literal), no `default_server`, and a product-prefixed `map` variable so it cannot clash with a `$connection_upgrade` map defined elsewhere. `[::]` listeners are emitted only if the host has IPv6 enabled (`/proc/net/if_inet6` non-empty). The bootstrap certificate is self-signed, generated with `app.platform_admin.cert_service.generate_self_signed_certificate` for `--server-name` and the host's addresses, as the Docker HTTPS bootstrap does. The key is 0600 owned by `datarelay-control`; the nginx master process runs as root and reads it before dropping privileges.

### 9.4 Privilege-separated apply (replaces `reload_server.py` natively)

The API runs unprivileged with `NoNewPrivileges=yes`, so sudo cannot work and is not used.

1. The API writes `requests/<uuid>.json` (temp file + rename) with exactly: `request_id`, `action` (`apply`), `tls_enabled`, `redirect_http_to_https`, `http_port`, `https_port`. At most 4 KiB.
2. `datarelay-control-nginx-apply.path` starts the root oneshot.
3. The helper processes requests oldest first. For each: reject symlinks, non-regular files, files not owned by the service user, oversize files, unknown or missing keys, ports outside 1-65535 or reserved; render with the same pure renderer, from the root-owned release, with paths and server name taken from the env file, never from the request; back up the current drop-in; write the new one atomically; run `nginx -t`. If TLS was requested and `nginx -t` fails because of the certificate, render HTTP-only and test again (same fallback as `apply_nginx_runtime` today). Any other failure restores the backup. On success: update `GDC_HTTP_PORT`/`GDC_HTTPS_PORT` in the env file (atomic, backup kept), `systemctl reload nginx`.
4. The helper writes `results/<uuid>.json` (`status`, `tls_active`, `message`, `nginx_test_output` truncated to 4 KiB) and deletes the request.
5. The API polls for the result for up to 30 s and returns it to the UI. No result means "pending" and is shown as such, not as success. The audit log records the request and the result.

The API reads the env file through its group read permission (0640) to show current ports (`GDC_PLATFORM_ENV_PATH`); it never writes it.

Implementation contract for the privileged boundary: the queue parent and
results/backup/journal directories are provisioned by the installer and
controlled by root; only requests and sibling staging directories are
writable by the service account. Request publication uses a no-replace
atomic rename from staging, and the consumer validates a pinned directory
descriptor and the opened regular file independently. The transaction core
has no privileged host operations. The host adapter must serialize with
lifecycle operations, keep a durable in-flight journal, revalidate trusted
paths/listener ownership, and recover interrupted transactions before
accepting another request. A failed recovery stops processing and must not
be represented as a successful apply. Result TLS state is authoritative
only when status is applied. The watcher remains disabled until that
adapter and installed-service verification are complete.


## 10. Installer (D4)

### 10.1 Shape

```
scripts/native-install/
  preflight.sh  install.sh  upgrade.sh  rollback.sh  backup.sh  restore.sh  uninstall.sh
  verify-native-bundle.sh  datarelay-control-ctl
  lib/{common,preflight,layout,postgres,nginx,systemd,secrets,state,bundle}.sh
  build/{compile-lock,build-frontend-dist,collect-noble-debs,build-native-bundle}.sh
packaging/native/
  systemd/  tmpfiles/  env/  postgres/  libexec/
```

They are copied into each release (`native-install/`, `packaging/native/`) and into the bundle root. All scripts are bash with `set -Eeuo pipefail`, shellcheck-clean, run as root, and log to `/var/lib/datarelay-control-logs/<command>-<timestamp>.log` and stdout. They never print secrets.

Current public `install.sh` accepts `--bundle DIR`, `--trusted-public-key PATH`, `--expected-public-key-sha256 HEX`, `--expected-publisher REF`, `--database-mode dedicated|external`, the port/server-name options, `--non-interactive` and mandatory `--dry-run`. The external dry run does not connect to the database. The public `operator.sh` exposes authenticated read-only lifecycle observation and planning; external observations use a protected `--database-url-file`, never credentials on argv. See the candidate operator guides. The following effectful lifecycle descriptions are internal design/qualification contracts, not currently available public commands.

### 10.2 Exit codes (all lifecycle scripts)

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | Failed, unexpected error |
| 2 | Usage error |
| 3 | Preflight failed; nothing was changed |
| 4 | Bundle verification failed; nothing was changed |
| 5 | Failed after changes; automatically restored to the prior state |
| 6 | Failed and could not restore; manual action needed (the log names the step and the backup) |
| 10 | A required confirmation is missing |

### 10.3 Install steps

1. Verify the bundle (section 12.3). 2. Preflight (sections 1, 7, 9.2; disk ≥ 5 GiB free on `/opt` and `/var/lib`). 3. Install missing OS packages from the bundle's local repository. 4. Create the user, group and directories (section 5). 5. Extract the release, create the venv from the wheelhouse with `--require-hashes`. 6. Write the env file with `bootstrap_env_secrets.py --native` (all secrets, salt, absolute paths, `GDC_DEPLOYMENT_MODE=native`, `APP_ENV=production`, `REQUIRE_AUTH=true`). 7. Provision PostgreSQL (section 7). 8. Install units and tmpfiles, atomically select the prepared release, run `systemd-tmpfiles --create` and `daemon-reload`. 9. Run `python -m app.db.validate_migrations --pre-upgrade --json` (fresh bootstrap code 2 is expected), then the explicit migrate unit; verify the actual candidate head before enabling and starting `datarelay-control.target`. 10. Generate the certificate and render the nginx drop-in through the helper (`native_nginx_helper render --initial`), `nginx -t`, reload. 11. Checks: `/health/live`, `/health/ready` through nginx over HTTPS, login with the seeded admin as the Docker installer does (`verify_login_endpoint`, `scripts/release/install.sh:982-1015`). 12. Write install state, print the banner (URL, the admin must change the initial password).

The initial administrator follows the existing seed contract (`admin` with `must_change_password`, or `GDC_SEED_ADMIN_PASSWORD` if the operator provides it), as `tests/test_release_install_bootstrap_contract.py` asserts for Docker.

### 10.4 Idempotency and state

`install-state.json` records version, mode (dedicated/external), ports, server name, the packages and files the installer added, whether it created the cluster, whether it disabled the nginx default site, and the last lifecycle operation with its result. Same-version read-only admission reports ALREADY_INSTALLED only after verifying live ownership and health; repairs are separately admitted internal operations. A different version requires the verified upgrade lifecycle. The public dry-run entrypoint does not perform repairs.

### 10.5 Acceptance

Fresh and alongside scenarios (section 13) pass; a second same-version admission with the same bundle changes nothing (file hash and permission snapshot identical, secrets unchanged); every failure injected at each step yields exit 3, 4, 5 or 6 as specified.

## 11. Upgrade, rollback, backup, restore, uninstall (D4)

### 11.1 Upgrade

1. Verify the new bundle; preflight; refuse a downgrade or the same version (exit 2).
2. Stage `releases/<new>/` and its venv while the old release keeps running.
3. Legacy salt step (section 6.4); add any new env keys with their defaults; back up the env file to `env.d/`.
4. Stop the scheduler, then the API.
5. Mandatory backup (11.3) and receipt `backups/upgrade-<from>-to-<to>-<timestamp>.json` (versions, Alembic revision, dump file name, SHA256).
6. `validate_migrations --pre-upgrade` from the new venv against the live database, with the same exit-code handling as `scripts/release/_release_migration_validate.sh`; ERROR (11) aborts.
7. Switch `current`, `daemon-reload` if units changed, run the migrate unit, start the target, run the install checks (10.3 step 11).
8. A verified reversal before possible migration returns exit 5. After durable possible-migration intent, or an unverified reversal, return exit 6 and preserve the receipt for explicit recovery. Never automatically replay a destructive restore.
9. Keep the two most recent previous releases; older ones are removed.

### 11.2 Rollback

There are no downgrade migrations. Rollback = stop services, switch `current` to the previous release, restore the pre-upgrade dump from the receipt (11.3 restore), restore the env file copy, start, check. `rollback.sh` without arguments uses the latest receipt; `--receipt FILE` selects one. Confirmation: `--confirm ROLLBACK` (exit 10 without it) because data written since the upgrade is lost; the script prints the receipt time first.

### 11.3 Backup and restore

- `backup.sh`: runs `scripts/ops/backup-postgres.sh` from the current release with `BACKUP_DIR=/var/lib/datarelay-control/backups` and `DATABASE_URL` from the env file, producing `pg_dump -Fc`, `.sha256` sidecar, 0600. Optional `--with-config` also writes a tar of the env file and TLS directory (0600), because without `ENCRYPTION_KEY` and the salt a database dump cannot be used.
- `restore.sh --dump FILE --confirm RESTORE`: verifies the digest; makes a pre-restore backup; stops the services; then
  - dedicated mode, as the `postgres` OS user: terminate connections to the product database only, `DROP DATABASE`, `CREATE DATABASE ... OWNER datarelay_control`, `CREATE EXTENSION pg_stat_statements`, then `pg_restore --no-owner --no-privileges --role=datarelay_control --exit-on-error --single-transaction -L <list>`, where the list is `pg_restore -l` minus the `pg_stat_statements` EXTENSION and COMMENT entries;
  - external mode: the target database must be empty (checked); restore with the app URL and the same flags;
  - then the migrate unit (brings an older dump to head), start, checks.
- Docker backups are not accepted by the native restore in this program (Docker→native migration is out of scope).

### 11.4 Acceptance

Upgrade N-1 → N preserves streams, routes, destinations, checkpoints, users and secrets and delivers exactly once after the upgrade; a verified pre-migration reversal ends with exit 5 and the old version serving; a failed migration ends with exit 6 and requires explicit recovery; rollback restores the pre-upgrade data; restore of a dump taken on another day brings back that data and the product runs.

### 11.5 Uninstall

- Default: stop and disable units, remove units, tmpfiles entry, the nginx drop-in (then `nginx -t` and reload) and `/opt/datarelay-control`. Keep `/etc/datarelay-control`, `/var/lib/datarelay-control` (including backups) and the database/cluster. Exit 0 with a summary of what was kept.
- `--purge --confirm-purge <hostname>` (exit 10 unless the typed value equals the host name, mirroring the offline reset confirmation): also drops the dedicated cluster (`pg_dropcluster --stop 16 drcontrol`) or, in external mode, prints the SQL for the DBA instead of dropping anything; removes `/etc` and `/var/lib` product directories, the user and group, and restores the nginx default site if the installer removed it. OS packages are never removed (they may be shared).
- Acceptance: after purge, the alongside snapshot (13.2) equals the snapshot before install.

## 12. Air-gapped bundle (D9)

### 12.1 Content

Delivered files (one directory):

```
datarelay-control-native-<version>-noble-amd64.tar.gz
datarelay-control-native-<version>-noble-amd64.manifest.json
datarelay-control-native-<version>-noble-amd64.manifest.json.sig
verify-native-bundle.sh            (convenience copy; the documented manual commands are equivalent)
```

Archive layout:

```
release/          the release tree (section 5) without venv
wheelhouse/       every runtime wheel, including datarelay_dataplane and datarelay_onprem_security
runtime.lock.txt  hashed lock including the two first-party wheels
debs/             .deb closure + Packages(.gz) index
frontend-dist/    (also inside release/frontend/dist)
scripts/          native-install/ and packaging/native/
sbom/             rust, python, npm, debs
BUILD_IDENTITY.json  VERSION  SHA256SUMS
```

`debs/` holds `postgresql-16`, `postgresql-client-16`, `postgresql-common`, `nginx` and `python3.12-venv` with their full dependency closure, downloaded in a clean `ubuntu:24.04` container whose apt sources are pinned to one `snapshot.ubuntu.com` timestamp recorded in the manifest's `release_ref` notes and in `sbom/debs.txt`. A bundle is built for one snapshot; rebuilding with the same snapshot gives the same package set.

### 12.2 Manifest and signature

The manifest uses the PF-12C schema accepted by `app/offline/signed_bundle_verifier.py` exactly: `schema_version=1`, `product_ref="datarelay.control"`, `release_ref`, `version`, `kind="product_release"`, `artifact_filename`, `artifact_sha256`, `artifact_bytes`, `publisher_key_ref`. Ed25519 detached signature over the manifest bytes, produced by the new `scripts/release/sign-native-bundle.py`. The trusted public key is given to the operator out of band, outside the bundle, and pinned by the SHA256 of its DER SPKI.

### 12.3 Verification on the target

1. Before any Python dependency exists, `verify-native-bundle.sh` uses only OpenSSL 3 and `python3` stdlib: check the key fingerprint (`openssl pkey -pubin -outform DER | sha256sum`), verify the signature (`openssl pkeyutl -verify -pubin -inkey KEY -rawin -in manifest -sigfile sig`), check `artifact_sha256` and `artifact_bytes`, reject symlinks, then extract and check `SHA256SUMS`. Failure: exit 4, nothing installed.
2. After the venv exists, the installer runs the canonical `scripts/release/verify-signed-offline-bundle.py` from the new release with `--operation install|upgrade` and records its result in install state.

### 12.4 Installing OS packages without a network

The installer creates a temporary apt source `deb [trusted=yes] file:<extract>/debs ./` (the trust anchor is the bundle signature checked in 12.3) with its own `Dir::Etc::sourcelist`, `Dir::Etc::sourceparts=-` and `Dir::State::Lists`, so the host's apt configuration is not touched. It runs `apt-get -s install --no-install-recommends <packages>` first and refuses if apt would remove or downgrade anything; then installs. Packages already present at the same or a newer version are left alone. Acceptance: the offline E2E scenario (13.1) installs, upgrades and uninstalls with all non-loopback egress blocked and counted; the test fails if any egress was attempted.

## 13. Verification plan (D10)

### 13.1 Environments

- **Authoritative:** GitHub Actions `ubuntu-24.04` virtual machines (real systemd, real kernel), new workflow `.github/workflows/native-install.yml`. The runner image ships PostgreSQL 16 and nginx: the *alongside* scenario uses them as the pre-existing services; the *fresh* scenario purges them first.
- **Offline:** the installer runs in a `systemd-run --scope` whose cgroup has an nftables rule `socket cgroupv2 level 2 "<scope>" counter drop` for all non-loopback egress; the test fails if the counter is non-zero.
- **Local reproduction:** a dedicated Ubuntu 24.04 VM with real systemd, using the same native installer contract. Not a release gate.

### 13.2 Lifecycle scenarios

`fresh`, `alongside` (pre-existing `16/main` cluster with a sample database, and nginx with a default site and one extra site; snapshot = `pg_lsclusters`, SHA256 of `/etc/postgresql/16/main/*`, a data checksum of the sample database, SHA256 of `/etc/nginx/**`, the extra site's HTTP response; snapshot must be unchanged after install, after upgrade and after `uninstall --purge`), `reinstall-same-version` (idempotent), `upgrade-n-1` (first release: the same commit packaged as two versions; afterwards: the previous published bundle), `upgrade-failure-autorollback`, `rollback`, `backup-restore`, `uninstall`, `uninstall-purge`, `offline`, `external-db` (PostgreSQL 16 on the runner as the external server with a non-superuser role), `pg-nonsuperuser` (item 8).

### 13.3 Functional

- `E2E-NATIVE-RUNTIME` gets an attach mode (`--attach-url`, `--attach-env`) that runs its One Stream → five Routes → five Destinations checks against the installed instance through nginx instead of starting its own processes.
- Browser Surface Reconciliation and the two-user Full User E2E (`docs/FULL_USER_E2E_SCENARIOS.md`) run against the installed native instance over HTTPS, including the network/HTTPS settings flow of item 10.
- Existing general code regression is independent of native installed-host qualification.

### 13.4 Native runtime performance

Measure the installed native product on a dedicated Ubuntu 24.04 host
using its actual API and scheduler. Record source and receiver event
identities, EPS, latency p50/p95/p99, CPU per event, peak memory and
30-minute RSS growth. Require zero delivery failures, exactly-once
delivery and RSS growth no greater than 10%. Record the measured
throughput and resource values without a comparative deployment
baseline or an invented absolute throughput target. The original
C-PERF product data-plane optimization requirements remain separate.

### 13.5 Engineering scenarios

New in `.engineering/tests.yaml`: `NATIVE-INSTALL-CONTRACT` (unit tests of sections 3-12, triggers: pr), `NATIVE-INSTALL-LIFECYCLE-E2E` (13.2), `NATIVE-INSTALL-OFFLINE-E2E`, `NATIVE-INSTALL-FUNCTIONAL-E2E` (13.3), `NATIVE-INSTALL-PERFORMANCE` (13.4); the last four are release gates for native releases. `RUST-NATIVE-DATAPLANE-PACKAGING` gains the release-wheel invariant (item 4). `.engineering/release.yaml` gets a native smoke command next to `scripts/release/public-smoke.sh`.

## 14. Excluded deployment work

Native Linux is the only active deployment roadmap. No comparative
deployment work, baseline provisioning, or alternative deployment
qualification is scheduled. Existing historical deployment assets and
general test infrastructure are outside this implementation program.

## 15. Phases and order

| Phase | Items | Content | Merge unit |
|---|---|---|---|
| 0 | 1 | Native design and WBS amendment | initial design |
| 1 | 2, 3, 4, 5, 15, 17 | Artefacts: matrix check, lock, wheel, dist, build identity, SBOM | PR 1 |
| 2 | 6, 7 | Absolute paths, archive setting, salt fix | PR 2 |
| 3 | 8, 9 | PostgreSQL provisioning, units | PR 3 |
| 4 | 10 | Native nginx helper, frontend copy | PR 4 |
| 5 | 11, 12, 13, 14, 18 | Lifecycle scripts | PR 5 |
| 6 | 16 | Bundle and signing | PR 6 |
| 7 | 19, 20 | Native CI, E2E and operator documentation | PR 7 |

Items are started in numeric order (D1); 3, 4, 5 and 8 may overlap. A phase is complete only when its tests pass in CI; Phase 7 completes the program only when every scenario of section 13 passes on one commit.

## 16. Tests: keep, retarget, add

| Test | Action |
|---|---|
| `tests/test_release_install_bootstrap_contract.py` | Keep for Docker; add native cases (seed contract, salt) |
| `tests/test_production_security_fail_closed.py` | Keep; add salt cases and native mode (`GDC_PROXY_RELOAD_TOKEN` not required); compose checks stay (Docker) |
| `tests/test_release_public_smoke_contract.py` | Keep (Docker); native smoke gets its own contract in `test_native_installer_contract.py` |
| `tests/test_macro_c_offline_package_contract.py` | Keep (frozen Docker package) |
| `tests/test_macro_c_offline_release_safety.py` | Keep; reusable invariants copied to `test_native_backup_restore_contract.py` |
| `tests/test_network_settings.py`, `test_nginx_runtime.py`, `test_reverse_proxy_bootstrap.py`, `test_reverse_proxy_healthcheck.py`, `test_admin_settings_api.py` | Keep Docker cases unchanged; add native cases |
| `tests/test_native_dataplane_build_contract.py` | Extend (item 4) |
| `tests/test_onprem_foundation_wheel_control.py` | Extend: the native lock and wheelhouse carry the same PF-9 wheel hash |
| `tests/test_compose_proxy_trust_contract.py` | Keep; add the salt pass-through check |
| `test_release_postgres_catalog_readiness.py`, `test_migration_integrity.py`, `test_database_url_resolution.py`, `test_dev_bootstrap_contract.py`, `test_dev_validation_*`, `test_foundation_package_build_auth.py`, `test_legacy_resurrection_gates.py` | Keep (Docker/dev scope) |
| `frontend/src/App.test.tsx:83-99`, `frontend/src/components/settings/admin-network-settings-page.test.tsx` | Keep Docker fixtures; add native fixtures |
| New | `test_native_install_preflight_contract.py`, `test_requirements_lock_drift.py`, `test_native_install_layout_contract.py`, `test_native_pg_provision_contract.py`, `test_native_nginx_apply_protocol.py`, `test_native_installer_contract.py`, `test_native_backup_restore_contract.py`, `test_native_bundle_contract.py`, `e2e/native-install/*` |

## 17. Risks

| Risk | Mitigation |
|---|---|
| A dependency without a manylinux wheel breaks `--only-binary` | Lock job fails loudly; build once from a hashed sdist and record the wheel hash (item 3) |
| `pg_stat_statements` pre-creation assumption fails on a PostgreSQL 16 minor | `pg-nonsuperuser` E2E with the negative control (item 8) |
| Docker installs fail closed after the salt change if upgraded without `upgrade.sh` | Clear startup message naming the fix; release notes; compose default keeps hashes unchanged |
| An operator's nginx has unusual includes or a `default_server` on the chosen port | Preflight requires `conf.d` inclusion, refuses ambiguous sharing; drop-in never claims `default_server` |
| `apt` closure drifts between snapshot and host updates | Simulate first, refuse removals/downgrades; one snapshot per bundle |
| Initial admin is `admin` with forced password change (parity with Docker) | Banner and docs require the change; `GDC_SEED_ADMIN_PASSWORD` documented; changing the seed contract needs a separate decision |
| Existing Docker lock-directory gap (fact 1) | Recorded; not changed under the freeze |
| systemd hardening breaks a code path not covered by tests | Full functional E2E runs under the hardened units; `systemd-analyze security` recorded |
| GitHub-hosted runner differs from customer hosts | Runner is stock Ubuntu 24.04; `fresh` purges preinstalled services; customer-like offline scenario |

## 18. Open owner decisions

- Docker → native migration of existing installs.
- Protection salt rotation.
- Next platforms (RHEL family, Debian, ARM64, other PostgreSQL majors) after the first native release is stable (D11).


### Runtime profile staging (implementation checkpoint, 2026-12-16)

The common native bundle build component is
`scripts/native-install/build/stage-runtime-profile.py`. On the supported
build host, supply a committed source snapshot, existing hash-locked
third-party wheel directories, and the two provenance-verified first-party
wheel artifacts from the existing native build. The component emits the
bundle's single complete `runtime.lock.txt` and exact `wheelhouse/` in a
new staging directory. With `--with-mcp`, the same component invokes the
canonical MCP lock verifier, deduplicates shared identical pins and stages
the existing optional schema and API systemd drop-in under
`release/packaging/native/mcp/`. Without that option, no MCP dependency
or optional file is staged. Selection does not enable the service or apply
the schema.

The complete lock is the input to the existing SBOM inventory/verification
and offline pip installation. First-party wheel provenance must be established
by the existing build/signature gates, not inferred from a newly computed
hash. The caller must use a source snapshot and private staging directory,
and must not publish failed or partial output. Full bundle composition,
signing, OS dependency staging, consent frontend build verification and
installed service lifecycle qualification remain separate acceptance gates.
The installer must continue using explicit operator-approved MCP configuration,
the existing schema CLI and existing product service, with no implicit client
enrollment or new grants.

The separate Native MCP and Native Installer development branches are not yet
a single release candidate. The component can be qualified against exact
artifact snapshots from both branches before their approved reconciliation;
that qualification must not be reported as a merged build or released installer.

### Unsigned bundle composition (implementation checkpoint, 2026-12-16)

`scripts/native-install/build/build-native-bundle.sh` invokes the common
Python assembler and the existing runtime profile, source identity and
SBOM validators. It consumes a committed source SHA, version, exact-SHA
frontend archive and checksum, the prepared wheel directories, the existing
dataplane wheel checksum, and prepared deb and SBOM directories. The
vendored security wheel is additionally checked against its committed
checksum. Use a new output directory within a private build workspace.

The application and native scripts are extracted from the selected Git
commit, not the working directory. The default profile excludes optional
MCP installation files. The MCP profile requires the canonical optional
lock, schema, drop-in and built consent page. The complete runtime lock is
the single inventory and offline-install input. The deb input includes
`Packages` (and optionally its matching gzip representation), exact
indexed .deb bytes for the required package set, and `sbom/debs.txt` with
one tab-separated package, version, SHA-256, source package and copyright
path per indexed package. This verifies index coverage, not apt dependency
closure or actual package installation. Those require the separately
qualified pinned Ubuntu snapshot collector and offline E2E.

The assembler rejects mismatched frontend identity, artifact hash,
unqualified Python/npm inventory, missing Rust inventory, missing deb
inventory or mismatched indexed bytes, links and non-regular archive
members. It emits only an unsigned deterministic archive and SHA-256
receipt, with both release and archive-root checksum inventories. It does
not sign, publish, activate a service, change permissions, or execute an
installer. The input provenance/OS closure, actual full-bundle build,
PF-12C signature/verification and install/upgrade lifecycle remain
independent acceptance gates. Unknown licenses must not be replaced with
invented values to satisfy the assembly gate.

### Pinned Noble package collection and pre-venv verification (implementation checkpoint, 2026-12-16)

Run `scripts/native-install/build/collect-noble-debs.sh --snapshot YYYYMMDDTHHMMSSZ --out NEW_DIR`
on the Noble amd64 build environment. The collector uses only the exact
official snapshot URL for noble, noble-updates and noble-security, the
Ubuntu archive keyring, signed APT metadata and an empty private dpkg
status. It downloads without installing, collects the actual .deb bytes
and resolved copyright paths, creates Packages/Packages.gz, and
independently solves the same exact versions using only that local index.
The output is `debs/` and `sbom/{debs.txt,debs-snapshot.txt,debs-offline-plan.txt}`.
The latter files must accompany the prepared Python/npm/Rust inventory.
The assembler checks the snapshot identifier and exact solver versions
against the package index and hashes. A build receipt is not an actual
offline installation/upgrade qualification. The clean-container build
and no-egress install gate remain separately required.

The trusted bootstrap distribution contains
`verify-native-bundle.sh` and `lib/verify-bundle.py` together. Obtain
these from a trusted installer distribution, not by executing unverified
archive content. Invoke with `--archive`, `--manifest`, `--signature`,
`--trusted-public-key`, `--expected-public-key-sha256`,
`--expected-publisher` and `--out` (a new directory in an operator-owned
private staging parent). The key and expected pin are outside the package.
OpenSSL 3 verifies the detached signature over exact private copies of the
manifest and signature. The Ed25519 SPKI algorithm/pin and PF-12C schema
are checked, the compressed archive is copied while hashing and measuring
the signed bytes, and only the verified copy is unpacked. Extraction
rejects traversal, duplicate paths, links, special files, sparse files
and special permission bits; bounded file count and expanded size prevent
unbounded staging (200,000 members and 20 GiB). Root and release
SHA256SUMS must cover every regular file, and version and identity copies
must agree. File ownership is not taken from the archive. Failure exits 4
without a verified output; success only establishes private staging.
It does not execute package scripts, activate MCP, modify database state,
or grant release/installation authority. The canonical product PF-12C
verifier remains required after venv creation. Release signing and
trusted distribution of the bootstrap are separate gates.

Native bundle versions now match the existing Foundation PF-12C numeric
version contract, not arbitrary prerelease strings. Snapshot provenance is
retained in the checksummed SBOM; the future signed release reference
must also record the snapshot as specified in section 12.1.

### Read-only host package planning (implementation checkpoint, 2026-12-16)

The build collector and host diagnostic share `lib/native_apt.py` for
private APT state. The helper supports only metadata refresh, download-only
and simulation; it has no package application call. After bundle verification
the installer can use `lib/apt-plan.py` with the verified local repository.
It copies the installed dpkg status into a private workspace, solves against
only local indexed packages and rejects any removal or downgrade using
Debian version comparison. An already newer installed package is not
replaced with the older bundle version. The diagnostic returns a plan
and explicitly does not grant installation authority. Recheck host state
before a future effectful transaction, and do not treat this simulation as
permission to upgrade shared services or as an actual install result.

### Inactive release preparation (implementation checkpoint, 2026-12-16)

The bundle includes the committed `connectors/` and `templates/` trees
used by the existing runtime registries, and the canonical
`scripts/ops/backup-postgres.sh` helper. The backend build digest remains
the established canonical digest; the added assets are covered by the
signed archive and release checksum inventories.

`lib/prepare-release.py` implements the inactive candidate portion of the
install transaction in a new private caller-owned workspace. It verifies
the signed bundle with the pre-venv verifier, copies the checked release
to a versioned directory, creates its venv at that stable absolute path,
and installs only named hash-pinned binary wheels with no index, no
dependency fetch and no inherited package configuration. It runs pip
check and compares the complete installed distribution/version set to
the runtime lock (excluding venv bootstrap tools). It then runs the
existing canonical PF-12C verifier from the candidate venv and compares
the product, publisher, version, release and exact manifest/archive
digests to pre-venv verification. A successful preparation receipt is
not an install-state file or installation authorization.

The private, atomically written preparation receipt records
PREPARING, PREPARED, FAILED or RECOVERY_REQUIRED and the current phase.
Ordinary failures clean up only the newly created inactive release;
interruption leaves PREPARING evidence and the same workspace cannot
be silently reused. A built venv must not be relocated, because its
entrypoint shebangs refer to the original absolute path. The later
effectful lifecycle must use the final version path and its durable
install-state/rollback contract. This component neither switches
current nor modifies host packages, databases, permissions, configuration
or systemd. The actual signed complete release, install orchestration,
activation and recovery of host effects remain separate acceptance gates.

### Installer admission and durable transaction (implementation checkpoint, 2026-12-16)

`install.sh --dry-run` accepts the bundle directory, outside trust key,
independent key pin and publisher reference, HTTP/HTTPS/PG ports and server
name. It verifies the canonical named signed artifact in a private temporary
workspace, checks the existing platform preflight, 5 GiB disk admission,
absence of existing product state, dedicated PostgreSQL cluster/port
collision, NGINX active/configuration admission, listening socket owners
and local-only APT simulation. The reserved-port set is read as a literal
from the signed release's existing network contract without importing
application code. NGINX sharing is only conditionally planned and still
requires the actual conflict check before activation. No package or
service effects are permitted by the dry run. At this checkpoint the CLI
supports fresh dedicated-mode admission only; an effectful invocation
fails closed. External database admission, same-version repair and
upgrade behavior remain to be connected.

The common transaction module follows the eleven effect phases of section
10.3 after verification and admission. Its operator-owned lifecycle lock
and journal `.install-transaction.json` live alongside the releases, not
in a service-writable directory. The journal is distinct from the final
`install-state.json` and records version, artifact digest, immutable
install-plan digest, mode and each phase intent/result, without secrets.
Atomic fsync-backed writes precede each effect. A failed effect, including
a partially completed phase, is compensated in reverse order. Compensation
must independently confirm restoration; an unknown or failed restoration
stops with exit 6 and retains dependency evidence. A resource-specific
callback may explicitly report RETAINED only after verifying identity and,
for a database/migration, confirmed shutdown. This permits safe earlier
non-destructive cleanup, but still records exit 6. Retained phases are
rechecked on explicit recovery; active runtime phases cannot use this
outcome. Exit 5 is reserved for all begun effects confirmed restored. Interrupted work cannot be silently
replayed; explicit reconciliation binds the same artifact and install
plan and requires resource-specific compensation handlers. Actual host
handlers and completed-install repair are not yet implemented. Fixture
tests alone cannot qualify host compensation.

The release preparer now exposes the same candidate-building function
for the final absolute version path, without relocating a venv. The
atomic current-pointer helper verifies expected old and exact product
version targets under the lifecycle lock. No live pointer has been
switched in qualification; only private filesystem tests were used.

The pre-venv verifier intentionally extracts regular files with private
modes. After runtime and canonical signature verification, candidate
preparation normalizes its own tree to the section 5 runtime permissions:
directories and executable files 0755, other files 0644. The expected
owner/group must match the preparing operator (root:root for the eventual
host installer). Hardlinks, special modes, foreign owners and unexpected
symlinks are refused; only standard venv interpreter/lib64 links are
allowed, and chmod never follows them. This does not modify any active
release or the outer private verification workspace.

### Configuration and PostgreSQL phase implementation (2026-12-16)

`lib/install_database.py` provides the concrete fresh configuration,
dedicated database bootstrap, external read-only admission and migration
phase operations for the native installer. The existing native env template,
`bootstrap_env_secrets.py`, dedicated `bootstrap.sql`, PostgreSQL preflight
and Alembic validator are reused. Fresh configuration is published atomically
without replacement; existing secrets are never regenerated. Credentials
are not put in command arguments or exposed in phase results.

Dedicated provisioning verifies PostgreSQL 16, the expected socket/port,
data directory, authenticated administrator, default database inventory and
absence of the product role before executing the committed SQL with the
generated password via stdin. Root host execution is restricted to the
dedicated 16/drcontrol data directory and PostgreSQL socket; host psql
uses the postgres OS account. External mode never invokes this SQL.
After bootstrap, the application login role, database ownership,
UTF8 encoding, restricted role attributes and required extension are checked.

Fresh migration uses the existing read-only external admission and
`validate_migrations --pre-upgrade --json` before the explicit migrate
operation, then independently confirms the exact single candidate head.
The shared migration integrity query now excludes relations belonging to
the required pg_stat_statements extension using pg_depend membership,
not a broad name or view exemption. Ordinary application views/tables
continue to prevent an unsafe fresh bootstrap. No shipped migration was
edited and no application role privileges were increased.

The actual private PostgreSQL fixture demonstrated role/database bootstrap,
fresh migration, full Alembic upgrade as the restricted owner, existing
admin seed command, exact revision and mandatory password-change flag.
The fixture executed the canonical migrate unit commands directly, not
via systemd; full host resource creation, compensation, real systemd,
external DBA recovery/repair and the effectful install entrypoint still
require integration. The fixture is not a release qualification.

### Concrete package, unit and initial HTTPS phases (2026-12-16)

The transaction order stages the committed systemd units, dedicated
PostgreSQL dependency drop-ins, tmpfiles and expected current pointer
before the explicit migration. API and standalone scheduler activation
follows verified migration. The phase adapter starts/stops the enumerated
product services and checks systemd state independently, not only the
systemctl exit status. Existing unit files are never replaced. The protected
unit receipt binds newly published file inodes and digests; compensation
refuses changed or unknown resources and only removes empty owned drop-in
directories. The runtime nginx apply watcher is still not enabled.

The initial proxy phase uses the existing certificate generator and
native renderer, checks the TLS key pair, publishes only a new product
drop-in, rejects even exit-zero nginx conflicting-server-name warnings,
and removes only the receipt-bound site during failure recovery. HTTPS
probes verify the certificate/SNI and actual liveness, readiness and login
on loopback. The existing health-route authentication contract now covers
the exact GET/HEAD /health/live and /health/ready paths, like /health.
No descendant or ordinary protected API is exempted.

The local package effect handler re-solves the exact hash-verified .deb
files against current installed state, using --no-download, --no-remove,
and no external repository. Simulation rejects configure-only work outside
the admitted package/version set. Verified files are staged in a private
APT archive cache using the exact APT archive names, including epoch
encoding. The APT v3 pre-install hook checks the frontend lock, dpkg and
extended-state fingerprints, and the unpack/configure operations against
the admitted package identities and archive digests before publishing
temporary package-service and cluster guards. The post-invoke hook removes
only receipt-bound guards while the frontend lock is held; interrupted
cleanup requires both frontend and dpkg locks before removing a retained
guard. Operator files are never replaced. Private-state tests execute
real APT hooks with dpkg replaced by a failing executable, not real host
installation. APT selection bookkeeping uses a verified private copy of the original
extended-state file rather than writing the host file. The locked
admission checks the copy, the post-invoke hook checks that the host
marks did not change, and the parent rechecks before recording success.
Existing automatic/manual marks (including any stale entries) remain
byte-identical, or an originally absent file remains absent. New
packages get no new automatic-removal mark from this installer: in
the ordinary case they are manual, consistent with preserving shared OS
packages on uninstall. External mark drift fails closed without rewriting
operator state. Real APT success with a fake dpkg verifies this
bookkeeping; actual successful maintainer scripts and complete live-host
concurrency qualification remain separate acceptance work. Package state changes and ambiguous maintainer-script
effects are not automatically reversed by removing or downgrading shared
packages; recovery requires explicit reconciliation. The actual effect
handler must run within the confirmed host installer and is not available
through the dry-run command.

Qualification at this checkpoint includes real local-file APT simulation
and real private PostgreSQL, Uvicorn and nginx HTTPS health and login
with production authentication enabled. Unit file staging/compensation and
systemd command/state contracts were exercised in fixtures, not a live
systemd install. The OS package effect handler was not executed against
the shared development host. The remaining full host orchestration must
supply the protected lifecycle root, service account, directories and
provisional inaccessible install-state file, cluster creation/compensation,
fixed-path TLS publication and final state, then qualify the actual
effectful install and recovery in a disposable systemd environment.

### Integrated fresh-host backend (2026-12-16 implementation checkpoint)

The internal FreshHost backend in `native-install/lib/install_host.py`
binds the eleven concrete callbacks to the existing durable transaction.
It creates a new protected lifecycle root after verified-bundle admission,
uses the exact admitted package plan, creates the named system identity
and layout, builds the immutable version at its final path, prepares
configuration, provisions only 16/drcontrol, stages units/current,
migrates, activates the runtime, publishes initial HTTPS, verifies health
and login, and records a final verified install-state projection. The
protected transaction journal is the authority for COMMITTED status;
the projection alone is not a successful install.
Before the final projection, the backend checks the recorded account and
directory identities, prepared release/current, exact configuration
digest, migration and HTTPS health evidence, dedicated running cluster
or external admission, active product units and their complete published
file inventory, package application receipt, nginx site and TLS file
identities/digests. The schema-2 projection enumerates installed files
and directories and binds the plan digest; its exact bytes and protected
package/unit/nginx receipts are digest-bound in the host receipt before
COMMITTED. The internal committed-install reader requires all eleven
APPLIED phases, matching transaction identity, unchanged receipt digests
and the original projection inode, owner, mode and bytes. It supplies
historical committed evidence for future lifecycle admission, not a live
health check or repair authorization.
The sealed release (including the installed venv) is fingerprinted
immediately after preparation and checked again at commit and reinstall
admission. The fingerprint covers relative paths, types, modes, file
contents and the permitted venv link targets. Root-side canonical
configuration imports suppress bytecode writes to the sealed tree.
Internal same-version reinstall admission requires the original
authenticated bundle and immutable plan under the lifecycle lock;
different versions require the upgrade workflow and same-version
artifact or plan drift requires reconciliation. It checks live resource
ownership/integrity, local package closure, current database revision,
and certificate-verified HTTPS live/ready GETs without reusing the seed
administrator password. A healthy installation yields ALREADY_INSTALLED
with no resource changes. Changed, unavailable, or missing resources
yield RECOVERY_REQUIRED without modifying operator data. The internal bounded current-link repair restores only a missing
`current` symlink to the exact committed version, after all other
resource, package and database checks pass with the product runtime
already active. Publication is atomic no-replace, including a racing
operator file. Protected host-receipt intent precedes publication;
certificate-verified health and exact pointer readback precede verified
repair status. A failed/interrupted repair retains its intent and any
published pointer for explicit revalidation; normal reinstall admission
refuses pending repair. The original install projection remains historical;
the protected host receipt records the latest pointer repair.
Fresh installs also retain the exact non-secret planner record and its
existing digest; read-only plan retrieval refuses missing or mismatched
plans rather than inferring them from incomplete projection fields.
No secret regeneration, service restart, database effect or overwrite
of operator state occurs in pointer repair.

Bounded unit-file repair uses the original committed unit inventory and
sealed release bytes. Only absent unit, dedicated drop-in and tmpfiles
configuration files with existing receipt-owned parent directories can
be published; altered or foreign files (even byte-identical replacements)
and missing/changed drop-in directories require reconciliation. All
other resources, active runtime, package closure, database revision and
HTTPS health must pass. Original resource receipts remain immutable:
the protected host receipt records replacement inode/digest intent before
atomic no-replace publication and reconciles interrupted writes. Normal
admission uses verified replacement identities and refuses pending repair.
This path does not reload the systemd manager, start services or create
runtime directories. The initial-install compensation API remains scoped
to its original receipt; future uninstall must account for the verified
replacement identities.

Explicit bounded runtime repair is separate. It requires an enabled active
target, inactive migration, exact loaded product fragment and dedicated
drop-in paths, no pending jobs, no required daemon reload and only active
running or cleanly inactive/dead API/scheduler units. Other resource and
database checks must pass before each start. Only a confirmed inactive
API or scheduler is started, with --job-mode=fail; active units are not
restarted. Direct dependencies must already be active and job-free;
unexpected Wants, failure/success hooks, bindings or conflicts are
refused, as are active shutdown conflicts. No enable, reset-failed,
migration or cluster administration
is issued. Durable intent precedes each start; ambiguous starts and
health failures require revalidation rather than automatic restart.
Both repair paths require verified postconditions and retain uncertain
effects. Existing config/secret/TLS changes, missing directories, stopped
targets, failed units and manager-reload reconciliation remain outside
the bounded repair implementation. No shared-host service effects were
executed for qualification. The public CLI remains dry-run-only. Failed installs mark an existing
owned projection RECOVERY_REQUIRED when directory compensation reaches
it; the protected journal remains authoritative if recovery stops earlier.


### Native lifecycle completion batches (2026-12-16)

The remaining WP-I work is grouped into end-to-end operational batches,
not individual callback milestones. Complete implementation within a
batch before its combined affected regression and integration evidence.

| Batch | Scope | Completion condition |
| --- | --- | --- |
| WP-I-A | Backup, restore, data integrity and recovery | Verified native archive/config capture, receipt, dedicated/external restore orchestration, pre-restore backup, quiescence, migration/health, actual isolated DB data/rollback evidence |
| WP-I-B | Upgrade, rollback, version and configuration lifecycle | Exact verified candidate, compatible env preservation, mandatory backup, migration and switch, rollback and retention, N-1 to N data and delivery verification |
| WP-I-C | Operator CLI, repair and uninstall integration | Public lifecycle commands with canonical confirmation/exit semantics, repair/reconciliation, default keep-data uninstall, explicit purge handling and owned-resource verification |
| WP-I-D | Disposable Ubuntu Noble qualification | Actual fresh/alongside/external installation, reinstall/repair, backup/restore, upgrade/rollback/uninstall, failure injection and complete lifecycle E2E |

WP-I-A implementation checkpoint: the internal backup adapter reuses the
canonical PostgreSQL backup shell helper with a password-free libpq URI
and separate password environment. It pins the private backup directory,
stages a custom archive and SHA256 sidecar, verifies the archive TOC,
optionally packages the exact committed env and TLS files into a fixed
regular-member 0600 tar, checks source evidence again and publishes
without replacement. The native receipt is fsynced and published last;
incomplete, corrupt, foreign or legacy receipt-less sets are not accepted
for native restore. This is integrity evidence, not encryption, signed
backup provenance or proof of a clean restore. Configuration bytes are
read from verified fixed members, never extracted by archive path.

The installed-host online backup admission holds the lifecycle lock,
binds the original verified release/plan and live resources, and checks
the database revision and configuration again before publication.
The internal empty-target restore primitive verifies the native receipt,
hash, custom archive and exact confirmation before any restore effect.
Read-only admission queries the same libpq endpoint as pg_restore,
requires PostgreSQL 16 UTF8 primary and schema privileges, checks user
schemas and catalog objects including routines and types, excludes only
required extension members and their internal dependencies, and refuses
nonempty targets. The restore list omits the pg_stat_statements extension
and its extension comment; pg_restore uses no-owner, no-privileges,
exit-on-error and a single transaction. The restored Alembic revision
is independently checked.

The internal installed-host restore orchestration holds the existing
lifecycle lock and binds the authenticated installation, source archive,
compatible exact Alembic revision and original configuration. Explicit
RESTORE confirmation and an operator assertion of exclusive writer
quiescence are mandatory. The optional archived encryption key and
protection hash salt must match the current configuration; cross-artifact
restore requires configuration evidence. An archive without configuration
requires the operator to have preserved the original matching secrets;
no secret reset or replacement is performed. Exact loaded unit definitions
and settled states are checked. The scheduler, API, then target are
stopped without disabling the installed target; a verified pre-restore
backup (including configuration) is mandatory before a database effect.
Empty external targets receive a safety archive with null revision,
which cannot itself be selected as an application restore source.

Dedicated mode revalidates the fixed cluster directory, system identifier,
port, role, product database OID, owner and absence of connections.
The database recreation implementation refuses active connections
instead of forcibly terminating unknown clients; only the exact product
database may be recreated with explicit confirmation, never other
databases or the cluster. A non-FORCE drop is intended to refuse racing
connections. Actual isolated PostgreSQL recreation has now been verified; host lifecycle qualification remains pending. External
mode requires an already empty database and never performs cluster
administration. Both modes check for other database sessions and
revalidate the pre-restore backup and archive before restore. A session
snapshot alone is not a distributed exclusion mechanism: unrelated
concurrent writers must be excluded by the operator/DBA throughout.

Durable host-receipt phases precede quiescence, backup, recreation,
restore, migration and activation. A failure or interruption blocks
ordinary reinstall/repair/backup admission. Unknown effects are not
replayed; the verified safety archive and phase are retained. Only a
durably restored and migrated operation interrupted during activation
or verification can be reconciled by read-only backup, head and live
health checks; earlier uncertain effects require explicit recovery.
The canonical existing-revision pre-upgrade validator and migrate unit
are reused; runtime activation requires exact settled unit definitions
and dependencies, then HTTPS health and head verification. The public
CLI remains dry-run-only.

WP-I-A evidence: isolated PostgreSQL 16.16 archive restore, empty-target
safety backup and transaction rollback have real database coverage.
The previously blocked dedicated recreation fixture was retried using
the same authorized development host and passed: explicit confirmation
and exact database identity are required, the private product database
is recreated and its archive restored, and sibling database data is
preserved. Service orchestration and interruption tests use controlled
test adapters; actual systemd lifecycle qualification remains pending.
No production or shared-host database/service effects have been performed.

WP-I-B implementation checkpoint: inactive candidate preparation uses
the existing signed bundle verifier, absolute versioned venv preparation
and sealed tree fingerprint. Numeric version admission refuses
same-version/downgrade candidates, and the original committed install
record is not overwritten. A separate protected upgrade receipt records
staging intent, exact original/candidate artifact identities, original
plan digest, candidate directory identity and tree seal, original DB
revision and candidate head, configuration before/after hashes and
added-key inventory, changed unit digests and the private APT plan.
The canonical existing-revision pre-upgrade validation runs from the
candidate with a private proposed environment; existing values and
operator comments are preserved byte-for-byte, only missing signed
template defaults and the canonical legacy salt additions are planned.
Required existing secrets must be present, and new loader/session
environment defaults or secret defaults are refused. No live env is
rewritten during staging. Revalidation requires all readiness evidence
to match, and verifies the seal before executing candidate code.
Interrupted staging retains the original active release and never
implicitly replays a partial candidate. The original installation
remains usable while only inactive staging is recorded; any later
runtime transition blocks normal lifecycle admission pending reconciliation.

The native pre-upgrade backup receipt binds a verified full configuration
and PostgreSQL archive to the original version/artifact/revision, exact
preparation digest and candidate version/artifact, including the
original env hash. Publication is atomic no-replace and receipt-last;
verification rechecks the archive, configuration and complete binding.
The pure retention planner retains the active release and two previous
committed versions, detects conflicting identities and never deletes
unrecognized directories. The execution engine now binds the immutable preparation throughout
all subsequent phases, records intent before quiescence, verified
pre-upgrade backup, configuration, unit files, current switch, migration,
activation and commit, and retains the exact failed phase. Concrete host
adapters implement service quiescence, canonical backup/receipt capture
with source revision and database identity revalidation, mandatory
configuration archive verification and a private standalone env.d copy,
and exact owned configuration and unit/drop-in/tmpfiles replacement.
No live file transition can precede confirmed backup publication.
Every replacement binds the planned old/new SHA256 and original inode,
parent identity and staged replacement inode before atomic rename;
readback verifies the actual file. The original unit and host receipts
are retained, including prior verified repair inode overlays. The
candidate unit verifier checks the entire inventory, including unchanged
files, against those original receipts and completed transitions.
The reverse file primitive admits only the recorded old or new inode
and exact archived bytes; its new rollback inode is separately
journaled. Unknown/foreign files are not replaced. The lifecycle lock
serializes supported operations; an operator must not concurrently
modify protected paths outside the lifecycle engine.

The ordered transition engine is exercised with controlled effect
adapters, including failed quiescence/capture, file changes, migration,
activation and commit, and process interruption. Commit requires
candidate, source, plan, tree, configuration, head and backup binding.
Exit 5 is permitted only after an independently confirmed rollback
adapter; ambiguous failures remain exit 6. Once candidate activation
may have accepted writes, no implicit data-destructive rollback is
attempted; operator-authorized reconciliation is required. This is a
conservative qualification boundary, not a completed implementation of
the automatic rollback acceptance contract in section 11.1.
Actual filesystem tests cover publication, interrupted intents,
same-content foreign inode, symlink, prior unit repair provenance,
and reversal without rewriting historical receipts.

The concrete first-upgrade execution entrypoint now connects the
admitted candidate, quiesced capture, backup-first config and unit
transitions, checked daemon reload for changed units, current switch,
existing-revision migration, activation, HTTPS/head verification and
active-release receipt commit. It revalidates the candidate package
closure before switching and at verification/commit. A candidate
requiring package changes is refused unless explicitly admitted by the
package-transition scope described below. Live package mutation and
compensation are not yet qualified. The original installation
projection remains historical. The active upgrade reader checks the
committed candidate seal, actual files and prior receipt lineage,
migration head and HTTPS; ordinary lifecycle entrypoints other than backup still refuse
post-stage upgrade records until active-version authority is integrated
throughout repair, restore, reinstall and subsequent upgrades.

Before migration intent, rollback can reverse exact owned configuration
and unit files from the verified archive or sealed source, restore
the original current pointer, reload changed units and resume the
original runtime. All reverse file effects record fresh inode lineage.
Foreign files and changed pointers are refused. A rollback is only
reported verified after original resource, revision and health checks.
The original receipt is preserved; rollback resource evidence is stored
in the transition receipt. Unknown migration effects and candidate
activation effects require explicit reconciliation. Actual database
rollback after migration, operator-selected rollback after a successful
upgrade, subsequent-version history/retention cleanup, and actual
N-1/N systemd and delivery qualification remain outstanding. Public
effectful commands remain disabled. The current tests exercise the
orchestrator through controlled adapters and actual isolated file
transitions, not a production upgrade.

The ordered engine is not yet connected to a complete host execution
entrypoint. Remaining WP-I-B integration: active-release authority and
historical projection/receipt lineage, final current switch,
package changes and daemon reload, migration/activation and verified
commit on that authority, and concrete rollback/reconciliation
(including exact backup restoration and retained-release history).
No actual host upgrade or automatic database rollback has been
performed. Public effectful commands remain unqualified.

The dedicated cluster is created with explicit data directory/socket/port,
then its recorded identity and actual pg_lsclusters inventory are checked.
Ubuntu's generated cluster configuration belongs to postgres; configuration
writes run as that owner, require the existing conf.d include and replace
only the newly created cluster HBA. The TLS generator includes observed
global unicast host addresses and the selected server name. The initial
certificate trust copy remains under the root-owned lifecycle directory
so a replaceable service-owned TLS file cannot substitute the health
probe's trust anchor. State/TLS file creation uses pinned directory
identity and exclusive no-follow writes. The provisional install-state
file exists before the unit's InaccessiblePaths setup.

The internal fresh-host backend supports dedicated and external modes.
External mode plans PostgreSQL client tools only and rejects local
server-package actions. Its nominal pg port is retained for the existing
nginx renderer but does not reserve a local database listener. External
mode never provisions, starts, stops or drops a local or remote cluster,
and never installs dedicated PostgreSQL unit dependencies. Its protected
configuration identity and content digest are rechecked before database
admission and migration; endpoint-overriding URL query parameters are
rejected. The existing restricted-role recommendation remains a warning
for superusers, as specified in 7.4. Read-only admission additionally
checks public schema USAGE/CREATE, UTF8, writable-primary status and
ordinary non-table relations; pg_stat_statements-owned relations remain
exempt. A read-only connection to a private PostgreSQL 16.16 fixture
confirmed the restricted fresh role and rejection of missing CREATE,
missing extension and an unrelated view.
The public dry-run accepts --database-mode external for the host/package
plan without receiving credentials or contacting a database; actual
database admission is deferred to the internal backend after verified
runtime preparation. External reuse of an existing schema, repair,
upgrade, full rollback and public effectful invocation remain unavailable. The implementation preserves cluster data, secrets,
candidate and ambiguous service-account/directory effects rather than
automatically deleting them; after safe runtime shutdown such retained
effects require explicit reconciliation (exit 6), not a false exit 5.
Known retained configuration, release and service-account/directory
identities permit earlier non-destructive compensation; unknown or
changed identities still stop. Dedicated cluster recovery records stop
intent, checks exact inventory/port/path and confirmed non-running state,
and rechecks already stopped clusters without repeating a successful stop.
The internal explicit recovery entrypoint binds the original resource
receipt to the transaction under its lifecycle lock and never replays
fresh admission or apply. Its caller must supply the original authenticated
bundle and plan. No public recovery command is enabled.
The pre-activation full restore path, actual installed-host APT
concurrency and mark-preservation qualification, and live repair/reinstall
admission and installed-host evidence still need closure. The public install command continues to allow dry-run only
until real disposable-host installation and recovery qualification.
Private fixture tests of the callback order, cluster configuration and
identity-bound writes do not qualify root OS package or systemd effects.


### Effective-release online backup (implementation checkpoint, 2026-12-16)

The existing internal backup entrypoint resolves the effective version under
the same protected lifecycle lock. A committed upgrade uses the exact
candidate identity, release tree, effective configuration and migration head;
a verified pre-migration reversal uses the original version and independently
checks configuration/unit replacement lineage against the original receipts.
Pending transitions and uncertain migration or activation effects are refused.
The original installation journal, projection and resource receipts are never
rewritten. Source identity, current pointer, complete installed resources,
package closure, database revision, HTTPS health and optional env/TLS snapshot
are checked before and during publication by the existing backup engine.

Preparation now binds the verified extracted payload SHA256SUMS digest in
addition to the sealed release tree and artifact identity. Candidate package
closure is rechecked against this binding at switch, verification, commit and
effective-release backup. A self-consistent but different payload inventory
is not accepted. The internal authenticated-bundle caller contract remains
unchanged; legacy receipts without a candidate inventory binding are readable
as history but cannot authorize new candidate package/backup operations
without reconciliation. No public effectful CLI, package mutation, database
rollback, multi-version upgrade or actual installed-host E2E is qualified by
this change.


### Linked upgrade history and effective-version reinstall admission (2026-12-16)

The protected current upgrade receipt remains the only transition pointer.
A successor intent carries the SHA-256 of its predecessor receipt; the
terminal predecessor is published without replacement under its content
address before the current receipt is atomically replaced. The history
reader follows only the referenced chain, checks each archive digest,
original install identity, source/candidate identity, terminal predecessor
status, revision and configuration digest continuity, and rejects repeated
candidate versions, corrupt/missing links and excessive chain depth. No
directory enumeration or second active-version database is introduced.
The bounded history limit is 1024 receipts. A verified pre-migration reversal
does not advance the committed version. Retention planning derives the
current and two prior committed identities from this history; it does not
delete releases or authorize any effect.

An interruption before replacing the current journal preserves the previous
authoritative receipt; an exact already-published archive can be reused.
Archive publication uses Linux renameat2 RENAME_NOREPLACE after file fsync,
then directory fsync, avoiding a transient multi-link journal. Unsupported
no-replace filesystems fail closed rather than overwriting an existing path.
All linked receipt reads/writes require the original install identity and
validate the complete predecessor chain. These are internal journal
primitives, exercised with controlled transition adapters and real private
filesystem receipts; the host adapter still refuses a second upgrade
until effective configuration/unit/resource lineage is wired throughout its
effects. History inventory is not proof of current runtime health.

Internal reinstall admission now shares the effective-release verification
used by online backup for committed first upgrades and verified pre-migration
reversals. Exact authenticated bundle inputs, live resources, package closure,
migration head and HTTPS are required. Healthy admission is a no-op; pending
or foreign evidence is refused without fresh install, repair or service
restart. The original installation history remains unchanged. Restore,
effectful repair, multi-version host effects, actual database rollback,
package mutation and release cleanup remain unqualified.


### Linked host resource admission and successor preparation (2026-12-16)

The existing protected original host, package and unit receipts remain
historical authority. For a linked transition chain, the host folds every
committed config/unit change and verified pre-migration reversal from that
original baseline, requiring each prior committed release seal, signed unit
inventory, exact before/after hashes and owned file lineage. The final
projection is verified against live current, configuration, units, TLS,
package closure, database revision and HTTPS. Unit verification distinguishes
original inventory digests from effective bytes and replacement inodes.
Pending effects, foreign files (including identical bytes on a foreign
inode), missing archives and historical seal drift refuse admission.

Internal backup, no-op reinstall and active release reads consume the linked
projection, including when the last attempted upgrade rolled back or a
successor has only staged. The successor prepare and verify paths require
the authenticated effective source bundle and independently validated source
projection. They publish the linked staging receipt using the existing
archive mechanism, validate candidate configuration and unit changes
relative to that source, and recheck the exact predecessor and live source
before marking the stage prepared. They do not change current, reload units,
stop services, migrate databases or apply packages.

The internal linked activation adapter now derives the exact predecessor
source from protected history at each effect boundary. It reuses the
original ordered engine for quiesce, verified backup, configuration and
unit publication, pointer switch, migration, activation and commit. The
source and candidate payload/package closure checks remain read-only;
both are verified before linked execution and at each phase, and the
source alone must still be admitted for a pre-migration reversal. Backup
metadata is bound to the predecessor through the preparation digest.
A failed pre-migration transition restores the last committed source
rather than the original installed version. Uncertain migration or
activation still requires explicit reconciliation; no data-destructive
automatic recovery is enabled.

Existing first-transition execution remains supported. Effective-release
maintenance and explicit database recovery are implemented below.
Package transitions have guarded internal execution and recovery paths;
unproven package effects and release cleanup remain outstanding.
Earlier committed release trees must remain available for
history validation until retention is implemented without weakening the
evidence contract. Tests exercise actual internal dispatch, isolated real
config/unit/backup files and protected receipt transitions with controlled
database/service adapters. A running installed-host upgrade and public
CLI are not qualified by these tests.


### Committed install reader and predecessor binding

Original installation admission now validates the complete linked transition
chain through the canonical protected reader. Original-only lifecycle
operations still refuse linked history; explicit upgrade-aware readers
can recover the original install-state evidence without treating it as
live admission. A transition's predecessor digest must equal the
caller's exact source binding, even when a reversal leaves the active
version and artifact unchanged. Stale callers cannot read or publish a
later successor under an earlier predecessor identity.

Linked host integration fixtures exercise actual committed transaction,
resource receipt hashes and install-state inode/content binding rather
than substituting the committed install reader. Service and database
effects remain controlled test adapters.


### Effective-release maintenance

Internal repair of missing current, missing exact unit files and cleanly
inactive runtime now resolves the effective release from terminal Upgrade
history. Active source bundle identity, package closure, original resource
receipts, current configuration/TLS, expected DB revision and applicable
runtime health are checked before effects. No new runtime store or public
CLI is introduced. Maintenance intent and results are held under the
terminal transition's execution evidence, bound to active release, plan
and immutable preparation digest. Ordinary admission and successor
archiving reject unresolved maintenance; only the matching explicit
maintenance path can reconcile it. Prior original receipts remain intact.

Unit repair reuses the no-replace publisher and records source/effective
unit lineage. Historical projections fold repaired inode evidence before
the next transition. Missing files can be restored from the exact active
inventory; foreign existing files are refused. Runtime repair does not
reload or restart arbitrary units. A completed unit repair can be followed
by another Upgrade without losing historical ownership.

Internal restore and reconciliation reuse the existing ordered restore
engine with the active release, compatible backup revision and original
configuration/TLS. External databases still require an empty target.
Dedicated recreation still requires explicit RESTORE confirmation,
exclusive writers and verified safety backup; identity is checked
throughout quiescent restore and at successful verification. Uncertain
restore cannot replay. Activation/verification reconciliation rechecks
archive receipts and active health without replaying database effects.
No live destructive operation has been authorized or performed.

Isolated real-file fixtures and controlled service/DB adapters qualify
linked pointer/runtime/unit repair, repeated unit repair, interrupted
publication, repair followed by upgrade, external and dedicated restore,
including DB identity drift and archive tamper. Maintenance evidence checks
reject conflicting pending operations, invalid phase/head combinations,
incorrect preparation identity and malformed unit inventories. First
committed and first reversed transition pointer repair are covered.
Actual installed-host E2E and public CLI remain unqualified.


### Receipt-bound rollback planning

The internal read-only planner selects the most recent committed Upgrade,
or an exact named receipt in verified history. It refuses unsettled history
and unresolved maintenance. The target is the selected transition's
pre-upgrade release, not an arbitrary older directory or dump. Both active
and target bundle identities, package closures, historical resource seals,
archive checksum and preparation binding are admitted. Archived configuration
and TLS evidence, database endpoint, encryption identity and the target's
offline migration head are checked. Plan output contains identities and
digests, not configuration secrets. It binds the current history digest,
selected transition, archive, source/target revisions and file changes.

Planning does not perform any database, pointer, unit, package or durable
journal effects. A private temporary environment is used only for offline
graph validation. The plan identifies explicit ROLLBACK confirmation and
exclusive writer requirements; external targets still require an empty
database for actual restoration. A future execution entrypoint must
re-admit the exact plan under the lifecycle lock. Recovery of unresolved
migration or activation and explicit destructive rollback execution are
not yet implemented; the planner does not authorize either.

Tests cover current and named older receipt selection, selection after
a reversal or repair, archive/receipt tamper, incorrect bundle/graph/
configuration identity and unsettled transition rejection.


### Rollback event and ordered execution contract

An explicit rollback uses the same content-addressed transition chain, not
a second live authority or a mutation of a previously committed upgrade.
Its immutable plan binds the current history, selected pre-upgrade receipt,
target release inode/tree/payload, source and target revisions, configuration
and unit changes. The original committed receipt is archived before publishing
the rollback intent. The active ancestry is folded separately from the full
audit history; a rollback can select a committed ancestor, and a completed
rollback reactivates the target without erasing historical commits.

The internal adapter-driven engine requires exact revalidated plan equality,
ROLLBACK confirmation and exclusive writers. Quiescence precedes the
current-state safety backup; configuration and unit publication must have
complete durable file evidence before pointer switch and restore. No
downgrade migration is performed. Restore and activation intents are
persisted before callbacks. Failure retains the uncertain phase, blocks
ordinary admission and successor transitions, and never automatically
replays database effects. Only durable restore followed by activation or
verification can be reconciled via verified read-only postconditions.

Isolated file fixtures exercise latest and named older rollback, prior unit
repair, missing safety backup, missing configuration publication, missing
confirmation, ambiguous restore, activation reconciliation, active release
projection and subsequent successor intent. The original installation
receipts and committed predecessors remain unchanged. DB and systemd
effects are controlled adapters. The concrete dedicated host dispatch
is described below; external execution and actual installed-host E2E
remain outstanding. Test-only
tmpfs was used for filesystem fixtures when ext4 fixture creation exceeded
the remote command deadline; it does not qualify persistence after power loss.


### Dedicated host rollback dispatch and reconciliation

The concrete FreshHost rollback entrypoint recomputes the approved plan
under the same lifecycle lock used for execution. It binds the source and
target payload inventories, protected backup directory identity and stable
dedicated database identity in addition to the original plan and exact
archived receipt. Missing explicit confirmation, stale plans or unsupported
external database execution are rejected before any service effect.
The dedicated entrypoint does not execute external rollback; the separate
DBA-coordinated entrypoints below govern external mode.

The dedicated adapter checks the original resource history, both package
closures, configuration and TLS archives, and database identity at each
applicable phase. Quiescence and verified current-state safety backup
precede configuration/unit replacement and pointer transition. The existing
dedicated restore and empty-archive primitives are reused, without a
downgrade migration. The recreated database identity is persisted before
restoration; the target revision, resource ownership and HTTPS are checked
before committing. The same checks are repeated at the commit boundary.
Reconciliation uses the exact plan digest, both bundle inventories and
both archived backup receipts, and does not replay restore or activation.
Changing a backup directory inode, source inventory, archive bytes or
database identity fails closed.

Fourteen isolated host-dispatch scenarios exercise current and older
rollback, successor preparation, verification reconciliation, wrong plan
or confirmation, external refusal, archive/safety drift, uncertain
recreation and database/backup-directory/payload drift. Actual private
files and protected journals are used with controlled database and service
adapters; this is not installed-host or live PostgreSQL qualification.


### Interrupted upgrade reconciliation

The ordered upgrade engine retains the exact failed phase and refuses
automatic reversal as soon as migration may have started. Pre-migration
verified reversal remains unchanged. An interrupted migration, including
a legacy receipt in ROLLING_BACK with possible migration, is not
automatically reconciled or replayed. No downgrade migration or destructive
recovery is inferred from failure.

The internal reconciliation entrypoint requires explicit UPGRADE
confirmation and the exact interrupted receipt SHA-256. Only ACTIVATING,
VERIFYING or COMMITTING after durable migration completion and activation
intent are eligible (RUNNING after interruption or RECOVERY_REQUIRED).
Reconciliation re-admits the original installation, verified predecessor
chain, both payload inventories and package closures, sealed release,
pre-upgrade backup receipt, reconstructed configuration plan, exact
published file lineage, current pointer, TLS, runtime, database endpoint
and dedicated identity where applicable, target migration head and HTTPS.
It performs no host or database effects. Only after these postconditions
are verified is the protected journal committed. The prior phase, status
and receipt digest are retained and validated against reconstructed
pre-commit evidence; repeated reconciliation checks the committed proof
without replay. An inactive candidate, wrong head, stale receipt, changed
archive, file, bundle or endpoint is rejected with the existing receipt
unchanged. Subsequent ordinary maintenance remains governed by the existing
terminal evidence rules.

Isolated host fixtures cover first and linked upgrade reconciliation,
interruption at activation, verification and commit, and fail-closed
postcondition checks. Actual installed-host E2E and explicit recovery
for genuinely ambiguous migration effects remain outstanding.


### DBA-coordinated external rollback

External rollback uses the same ordered rollback engine with an explicit
DBA handoff. Preparation binds the selected archive, source and target
release payloads, backup directory and exact read-only database identity
(database, role, database OID, system identifier, server address, port,
PostgreSQL 16 version and primary status). The application role must
already be able to read the identity, including pg_control_system();
the installer does not change database permissions. Missing or invalid
identity is a refusal, not a reason to weaken the check.

Preparation quiesces product services, verifies the current safety backup
and records AWAITING_DBA at the durable BACKED_UP boundary. It does not
delete or recreate the external database or publish changed configuration,
units or current pointer. The DBA must arrange an empty restore target
while preserving the recorded identity and excluding other writers.
Resume requires explicit confirmation, the exact handoff receipt digest,
matching database identity, verified emptiness and unchanged backup and
release evidence. The shared restoration and activation sequence verifies
the restored revision and final health. Uncertain restore is never
replayed; read-only reconciliation is limited to proven postconditions.

Controlled host-dispatch and identity-query unit tests do not qualify a
live external PostgreSQL/DBA or installed-host lifecycle. Those gates
remain outstanding.


### Uncertain upgrade recovery assessment

The internal recovery planner reads the validated original installation
and complete linked journal under the lifecycle lock. Only unresolved
upgrade phases with durable possible migration effects are eligible.
The exact caller-supplied current receipt digest, protected backup
directory and verified pre-upgrade archive must match; the journal is
read again before returning the digest-bound plan. It exposes archive
fingerprints and release/revision identities, not configuration contents.
It does not read live DB state, exclude writers, authorize recovery,
change the journal, restore, migrate or activate anything.

A recorded historical DB identity is explicitly distinguished from live
identity verification. Older external upgrades lack a recorded physical
identity; they cannot be treated as proven same-database recoveries.
Neither a plan nor a matching revision establishes absence of partial
data changes. Actual recovery needs separate identity, writer exclusion,
safety backup, explicit authorization, durable execution and independent
postcondition verification. Existing read-only reconciliation for proven
completed effects remains separate. The effectful recovery path is not
implemented by this planner.


### Explicit uncertain-recovery safety capture

`prepare_uncertain_upgrade_recovery` is an internal admission and backup
operation, not the destructive restore command. It requires RECOVER,
exclusive writer confirmation, the exact assessment and receipt digests,
recorded physical database identity and already stopped application units.
The original and candidate payload closures, protected file lineage,
configuration/TLS, current pointer, recorded DB identity and a known
source or candidate revision must be revalidated. A revision match is
not proof of unmodified data. An intermediate or unknown revision,
unknown identity, reverse-file effects or unqualified package change is
not admitted by this implementation.

Recovery remains RECOVERY_REQUIRED. The existing upgrade journal records
BACKING_UP before capture and BACKED_UP only after the distinct safety
archive and receipt/configuration fingerprints have been verified. The
original interrupted receipt is reconstructed and digest-checked on read.
The returned AWAITING_EXPLICIT_RESTORE receipt is not a completed rollback;
normal reconciliation and repeated preparation cannot replay the pending
operation. An interrupted capture is retained for separate reconciliation.
No service start/stop, pointer change, database recreation or restore is
performed by this preparation path.

For external upgrades, explicit `external_recovery_identity=True` opts
into the read-only physical identity query before and during backup and
subsequent candidate checks. Existing external upgrades without recorded
identity are not upgraded to proven identity by assumption. Existing
DB privileges are required; no grants are made. The concrete host
preparation adapter has controlled first and linked transition fixture
coverage. The external identity opt-in still requires
additional integration coverage. No public CLI or live-host qualification
is claimed.


### Explicit uncertain-recovery database restore

The internal `restore_uncertain_upgrade_database` operation requires
RESTORE confirmation, continuous exclusive-writer exclusion and the
exact BACKED_UP recovery receipt. Both the pre-upgrade and safety backup
archives and their configuration/TLS fingerprints are reverified. The
stopped candidate resource lineage and payload/package closures are
rechecked. The dedicated path checks the exact historical DB identity
and safety-capture revision, then reuses the canonical explicitly
admitted non-FORCE recreation adapter. The external path requires the
DBA to have emptied the same recorded DB; it does not delete objects or
change privileges. Both paths require an empty admitted target and reuse
the existing single-transaction archive restore. Independent checks
verify the source revision and physical identity (a new database OID
for dedicated recreation, unchanged identity for external).

RESTORING is durably recorded before the restore effect. Any uncertain
outcome remains nonterminal and cannot be replayed, even with the newest
receipt digest. Only verified results reach RESTORED and return
AWAITING_RESOURCE_RECOVERY. The original upgrade migration/activation
flags and interrupted receipt digest are retained. No resource reversal,
service activation or terminal rollback authority is granted by this
operation; the separate completion path below handles them. Controlled first,
linked, dedicated and external host fixtures substitute database effects;
real PostgreSQL/DBA and installed-host validation remain outstanding.


### Uncertain-recovery resource completion

`complete_uncertain_upgrade_recovery` requires RECOVER, exclusive writer
confirmation and the exact RESTORED receipt. It independently checks
both backup archives, stopped candidate resources, source revision and
restored DB physical identity. It records REVERSING before using the
same owned-file/pointer reversal adapter as pre-migration rollback,
without repeating any database operation. Original installation receipts
remain immutable; reverse configuration/unit inode and content lineage
is retained in the existing upgrade journal. After verified reversal,
ACTIVATING intent and the resource projection are recorded before start.
Source package closure, configuration/TLS, endpoint, DB identity,
revision, runtime and HTTPS must all verify before terminal ROLLED_BACK.

The nested COMPLETE recovery proof binds the restored DB and reversed
resources to the original source. Original migration/activation flags
are never cleared; the original interrupted phase and digest remain
reconstructible by excluding the separately recorded reverse effects.
Normal active lifecycle and successor admission accept this verified
terminal reversal. The separate `reconcile_uncertain_upgrade_recovery`
path only accepts durable ACTIVATING intent and independently verified
already-active source; it cannot repeat restore, file reversal or start.
Interrupted REVERSING remains pending and requires explicit assessment.
Controlled first, linked and dedicated host fixtures exercise actual
private file/pointer effects with simulated DB/service adapters,
failed reversal, activation health failure/reconciliation, tampered
proof rejection and successor continuity. Live qualification and CLI
remain separate gates.


### Explicit local package upgrade transitions

The internal upgrade entry point admits nonempty package actions only
with explicit `allow_package_changes=True` in addition to UPGRADE and
exclusive writer confirmation. External mode additionally requires the
recorded read-only DB identity opt-in. The authenticated source and
candidate payloads and exact local APT plan are verified before effects.
After quiescence and verified pre-upgrade capture, a durable APPLYING
intent is bound to the preparation and action digests. The canonical
local APT engine runs in a distinct preparation-addressed journal
subdirectory; the original install package receipt is not rewritten.

APPLIED requires the exact canonical receipt, locked admission, guard
cleanup, preserved APT marks, and matching live dpkg/mark evidence.
Both source and candidate package closures, stopped application,
source DB revision and physical identity are rechecked before subsequent
configuration/migration. The full package state is checked throughout
this transition; historical resource projection checks the immutable
receipt digest rather than requiring old global package snapshots to
match current system state. Prior release rollback must independently
admit its package closure. Recovery after verified package effects
retains those packages only when both closures and exact current
package evidence are verified. This is not an OS package downgrade.

Any failure after APPLYING is recovery-required; no automatic APT
replay, downgrade, removal or implicit application rollback is allowed.
Unknown package outcomes still require operator assessment. Verified
package-effect failures before migration intent use the separate
recovery path below. Controlled
journal and linked-host fixtures substitute package-manager effects,
covering explicit scope, exact actions, failed admission, interruption,
receipt and state drift, incompatible source closure, and successful
activation. Live APT/systemd qualification and public CLI remain gates.


### Retained-package recovery before migration

`recover_upgrade_packages` requires an exact current receipt, RECOVER
confirmation and exclusive writer exclusion. An outer APPLYING state is
eligible only if the independent canonical APT receipt already proves
APPLIED, including lock admission, guard cleanup and unchanged marks.
An inner APPLYING state, missing receipt, changed host package state or
incompatible source/target closure is not promoted to success. The
recovery path checks package-manager locks and recorded guard absence,
source DB identity/revision and verified pre-upgrade archive. It does
not run APT, downgrade, remove packages or restore/migrate the database.

The same owned-file/pointer reversal engine records REVERSING before
resource effects and ACTIVATING before source start. Source configuration,
TLS, package closure, identity/revision and HTTPS are verified before
terminal ROLLED_BACK with explicit retained-package completion evidence.
The prior interrupted receipt is digest-bound, including its original
package transition state. The reconciliation mode only verifies an
already-active source with durable ACTIVATING intent; it never repeats
APT, file effects or service start. Uncertain reversal remains pending.
Controlled linked host fixtures cover recovery from outer APPLYING,
post-package configuration failure, failed health/reconciliation,
unknown package outcome and incompatible closure. Real APT and combined
post-migration retained-package recovery require further qualification.

### Retention seal evidence preparation

Historical verification currently depends on committed release trees. Before
any cleanup, preserve the original canonical seal records (paths, kinds,
modes, and hashes or approved symlink targets) without persisting executable
file contents. The archive is content-addressed by the existing lifecycle
tree SHA-256, not a new trust anchor. The digest format is unchanged.
Publication uses a protected mode-0600 single-link file, bounded streaming,
file fsync, no-replace rename, directory fsync and readback against the
original seal. Existing archives must verify and are not replaced. Foreign
inodes, seal drift, symlinks, hardlinks, missing required unit entries and
racing publication fail closed.

The internal archive operation admits a terminal exact-history digest under
the lifecycle lock, checks the active authenticated bundle, resource
projection, package closure, database revision and HTTPS health, then derives
cleanup candidates only from committed history (active plus two previous
committed versions retained). Archive evidence binds the original version,
artifact, directory identity and tree seal without changing any original
receipt, current pointer, database, services or release tree.

Archive presence alone does not authorize cleanup or substitute for a
missing live release. The internal retention operation requires explicit
PRUNE confirmation and the exact current terminal receipt digest. It
records REMOVING in the existing maintenance evidence before any removal.
It isolates only the exact verified version directory by no-replace rename
to a fixed quarantine name under the protected releases parent, then
removes it using the symlink-resistant descriptor-relative filesystem
primitive. Mounted trees, foreign paths, changed seals and inode drift
are refused. Unknown release directories, backups, configuration, packages
and service-writable data are not cleanup targets.

An interruption blocks ordinary lifecycle admission. Explicit reconciliation
requires the new exact receipt digest and PRUNE confirmation. Remaining
quarantine records must be an exact subset of the original verified seal;
partial removal cannot authorize foreign or modified content. The same
live active-resource, package, database revision and health checks apply
before and after removal. VERIFIED requires source and quarantine absence.
Repeated completed requests without new candidates are no-ops.

The linked history validates retirement eligibility at its original
terminal transition, preserving the complete original journal and all
backup receipts. Historical unit projection uses exact archived SHA-256
records only for journaled retired releases; an ordinary missing tree,
archive-only evidence, changed manifest, reappearing retired path or
unverified cleanup is not accepted. Active and rollback endpoints must
still have their actual sealed trees. Later history cannot reactivate a
retired version. The retention inventory excludes retired versions from
the next active-plus-two policy calculation but reports their identities
separately. Tests use private temporary trees, controlled database/service
adapters and actual file effects, including interrupted cleanup. No public
CLI or actual installed-host cleanup is qualified.

### Combined retained-package database recovery

The existing uncertain-upgrade recovery path is exercised with a real
protected canonical package receipt produced by a controlled APT adapter.
Linked upgrade fixtures cover both a migration interruption at the source
revision and failure after migration at the candidate revision. Recovery
requires the independently verified applied package state and compatible
source and candidate package closures. Explicit safety backup, explicit
source database restoration and explicit source resource reversal/activation
preserve the package receipt and do not invoke APT a second time. Live package
fingerprint drift and incompatible closure fail before the safety backup.
The fixture uses actual temporary file/receipt effects and controlled
package, database and service adapters; it is not actual installed-host
APT, PostgreSQL or systemd qualification.

### WP-I-C operator CLI — authenticated observation and planning

The common read-only entrypoint is `scripts/native-install/operator.sh`
with commands `status`, `history`, `rollback-plan` and
`recovery-plan`. It requires the original signed bundle, independent
trusted public key and SHA-256 pin, and expected publisher, using the
existing canonical pre-venv verifier. Where required, `--active-bundle`
and `--target-bundle` are independently verified in private temporary
workspaces. The installed original non-secret plan is recovered from its
committed digest and the original identity is checked before dispatch;
each backend operation re-admits its own receipt and lock scope.
History alone is not proof of live readiness; status uses existing live
reinstall admission. Rollback and recovery planning return existing
receipt-bound plans only. Recovery planning requires an exact receipt
SHA-256. External mode uses a protected owner-only regular single-link
0600 `--database-url-file` rather than a secret-bearing CLI argument.
Errors are bounded and do not include exception or command output.
Exit 2 means invalid usage, 3 missing root admission, 4 bundle failure,
6 lifecycle admission/recovery required, and 0 successful observation.
No public effectful operations are exposed by this entrypoint; the
existing install gate remains unchanged. Effect dispatch, uninstall/purge
and disposable-host qualification remain open.

### WP-I-C internal execution dispatch

The common operator parser and verified-bundle workspace now cover 24
internal effect commands: install and interrupted install recovery, backup,
three bounded repairs, stage/execute/reconcile upgrade, package
recover/reconcile, restore/reconcile, four rollback operations including
external DBA handoff, four uncertain-upgrade recovery operations, and
three retention operations. This is a qualification contract, not a
public activation switch. The public executable still registers only
the four observation commands; no command-line flag or environment
variable enables the effect contract.

Operation-specific confirmation and writer exclusion are checked before
bundle verification. Original, active, candidate and rollback target
roles are distinct and each supplied bundle is independently verified.
Install dry-run now returns the canonical plan SHA-256; internal install
dispatch must recompute the exact plan before invoking the existing host
engine. Interrupted install recovery reads the immutable original plan
from the matching protected transaction and host receipts, not a new
preflight. Committed plan recovery admits pending retention evidence only
for plan retrieval; each effect independently checks its own state.
Unknown backend outcomes fail closed; explicit DBA and recovery handoff
states use exit 6 rather than imply completed recovery. Exit 10 denotes
missing confirmation or required writer exclusion. No actual host
effects or public effect qualification result is implied.

### WP-I-C keep-data uninstall planning

The public read-only `operator.sh uninstall-plan` resolves the original
signed bundle and, where required, the verified active bundle under the
existing lifecycle lock. The plan requires a settled committed install or
terminal upgrade/reversal, exact effective configuration, units, package
closure, database revision and HTTPS health. It also checks loaded unit
definitions and the exact currently published unit and nginx inodes and
digests rather than reusing the original install's stale inodes.

Every remaining release tree must match its recorded identity and seal,
including verified reversed candidates. Retired versions must have
verified archived seal evidence and are excluded from removal inventory.
Unrecognized release names, unknown root entries, extra drop-in files
and unknown package receipt contents block planning. The canonical
inventory and original/history binding are SHA-256 addressed. The plan
preserves configuration, data, backups, logs, runtime directory, database,
account/group and OS packages. This is observation only; no deletion,
service stop, purge or recovery execution is authorized by the plan.
The next implementation must re-admit this exact plan, preserve durable
removal evidence outside the removed root and distinguish interrupted
effects without deleting unowned content. Purge is separate explicit
host-confirmed scope and remains unimplemented.

### WP-I-C keep-data uninstall execution and reconciliation

Internal `uninstall` requires UNINSTALL confirmation and the exact
read-only plan digest, recomputed under the original lifecycle lock.
It publishes a protected 0700 sibling evidence directory
(`/opt/.datarelay-control-uninstall`) and bounded immutable plan binding
before stopping product services. Ordinary committed lifecycle admission
and fresh installation are refused while that evidence exists.
Only verified product runtime is stopped and the target disabled.
Effective unit and nginx files are removed by exact inode/hash with
per-path durable removal intent and absence readback; foreign files
and unknown drop-in content are refused. A pending intent explains only
that exact absent file or directory. The manager is reloaded, product
units must be unloaded, and the shared nginx configuration is tested
and reloaded without stopping nginx. No package or database command is
issued.

The exact original root is atomically relocated into the protected
evidence directory. Existing lifecycle receipts remain byte-for-byte
preserved, outside the former installation root. All remaining release
seals are archived before current is removed, then the existing verified
retention removal primitive removes only the approved trees. An
interrupted release cleanup validates the remaining subset of the
original seal. Mounts, reappearing roots, foreign files, changed
receipts or lock identity are refused. COMPLETE requires original root
absence, unloaded units, absent removed resources, empty retained
release directory and verified seal evidence.

Public `uninstall-status` reports historical receipt state and exact
receipt digest with the authenticated original bundle. Internal
`uninstall-reconcile` requires explicit UNINSTALL and that exact
receipt digest; it resumes only the recorded phase and verified
postconditions. Stop and reload can be retried only through explicit
reconciliation with the respective state checks; no automatic replay.
The retained configuration, data, backups, database/cluster, account,
logs, runtime directory and OS packages are untouched. The protected
evidence directory intentionally remains after keep-data uninstall.
Reinstall from retained data and separately host-confirmed purge remain
to be implemented/qualified. Public effects remain gated, and real
systemd/nginx/installed-host qualification remains pending.

### WP-I-C explicit purge after keep-data uninstall

The internal purge engine requires a completed verified uninstall, its
protected original receipt and bundle, an exact purge plan digest, the
local hostname and explicit writer exclusion. It admits the exact
retained directory identities, bounded metadata inventory, original
local account/group identity and absence of processes using them.
Foreign owners, links, hardlinks, mounted trees, changed inventories and
shared accounts are refused. Dedicated mode checks the fixed PostgreSQL
16/drcontrol paths and cluster identity, exact database/role/tablespace
inventory and absence of additional clients and prepared transactions
before its single cluster-removal operation. The plan also binds the
original PostgreSQL configuration parent, the exact signed
datarelay-control.conf drop-in and its directory identity. On Noble,
pg_dropcluster removes its own generated files but can leave additional
configuration. After the successful drop and confirmed data-path absence,
only the verified product drop-in and its empty directories may be removed,
through pinned directory descriptors. Unexpected residual entries, changed
identity/content or an uncertain effect block completion and are never
recursively deleted or automatically replayed. External mode never
executes database deletion; it emits a credential-free SQL review
handoff for the DBA and does not generate automatic role deletion.
The external handoff also requires the retained configuration inode and
digest from the uninstall plan; older evidence without this binding
cannot authorize purge. The result explicitly reports external DB
retention. Shared OS packages remain installed.

New native installs place the root-owned operator log directory under the
protected /var/lib parent, not under /var/log (which may be group-writable
on stock Noble). The existing log-directory ownership, mode and purge
snapshot checks remain unchanged. Fresh admission refuses both the current
and legacy /var/log/datarelay-control paths if present. Installed legacy
epochs retain the exact log path recorded in the original host receipt;
there is no implicit migration or permission change. Legacy purge still
requires a protected parent and fails closed otherwise. Runtime services
continue logging to journald.

The protected sibling uninstall evidence contains the purge plan and
durable ordered effect intents. A pending destructive effect may be
reconciled only from independently observed complete postconditions;
unknown or partial effects are not replayed. The final verified marker
is persisted only after all resource absence and runtime checks pass.
The default nginx site is restored only if the original installer
removed it; configuration validation and reload follow. Existing
uninstall receipts remain protected. Public purge-plan and purge-status
are observation-only, and purge and purge-reconcile remain internal
qualification contracts. Real host/DB/account operations and alongside
snapshot qualification are not established by private fixture results.
Completed purge evidence may be retired by the separate archive
contract below. Retained-data reinstall uses its separate verified
staging and activation contract.


### WP-I-C post-purge archive and retained-data reinstall admission

A verified complete purge can be archived by internal archive-purge
with ARCHIVE confirmation and the exact purge receipt digest. Under
the existing evidence lock it rechecks all final postconditions,
the original uninstall receipt, the fixed protected parent and the
exact evidence inventory. It uses a no-replace atomic rename to a
content-addressed sibling; no receipts or data are erased. Unknown
entries, a destination collision, a stale receipt, or reappearing
product resources refuse archival. Ordinary fresh-install admission
continues to check all canonical paths, account, packages, ports and DB
conditions after the active evidence gate is retired. External DB
retention is not a claim that its database is empty. This is an
internal execution contract; no public effect gate is changed.

New uninstall plans also bind the active signed artifact identity and
verified DB revision. The public read-only retained-reinstall-plan
operation authenticates the original and exact active bundle, checks
the protected historical lineage and extracted payload, original
retained directory/account identities, configuration and TLS bytes,
install-state receipt, unchanged package closure, dedicated cluster
paths when applicable, and the existing DB revision and writer
quiescence through the read-only backup adapter. Any purge receipt
blocks this path. Older uninstall plans without the active artifact
and revision bindings cannot admit it. The returned plan is explicitly
non-authorizing: no fresh database provisioning, migration, seed,
secret rotation, or service activation is performed. Existing data reinstallation requires the separately journaled
reconstruction, activation and epoch publication described below.
External database system identity and the full canonical migration
graph must be verified before effect admission.

### WP-I-C retained reinstall release preparation

The new uninstall plan records a read-only database instance identity
(database OID and PostgreSQL system identifier, plus mode-specific
endpoint evidence). A restricted external role that cannot obtain the
identity can still uninstall; its retained data cannot authorize this
reinstall path. Retained planning must match the recorded identity,
not merely the same database name or migration revision.

Internal retained-reinstall-stage requires REINSTALL, explicit writer
exclusion and the exact retained plan digest. Original and active
bundles remain independently authenticated. Under the protected
uninstall evidence lock it records intent before creating the new
canonical installation root, then prepares a sealed release at its
final absolute venv path with the existing signed candidate builder.
The protected receipt binds the new root, release parent, lock, release
identity and seal. It rechecks retained configuration/state/TLS,
account and directory identities, package closure, DB identity and
revision, writer exclusion, unloaded product units, and the existing
canonical migration graph using read-only migration validation.
No migration, seed, secret generation, unit publication, current
pointer, nginx publication or service activation is invoked.

Public retained-reinstall-status is historical evidence only.
Internal retained-reinstall-reconcile requires the exact receipt,
REINSTALL and writer exclusion, and only revalidates a durably
PREPARED or STAGED release. Unknown partial creation/preparation is
not replayed; changed seals refuse reconciliation. The original
uninstall evidence remains in place, so ordinary fresh/committed
admission and purge remain blocked. STAGED explicitly does not
authorize activation. Unit/nginx publication, health and new epoch commit/archival use the
separate activation contract below; real installed host qualification
remains pending.


### WP-I-C retained reinstall activation and new lifecycle epoch

Internal retained-reinstall-activate requires REINSTALL, exclusive
writers, the exact STAGED receipt and verified active bundle. Internal
retained-activation-reconcile requires the current activation receipt
digest instead. The active artifact becomes the origin of a new
lifecycle epoch, rather than falsely recording fresh provisioning.
The protected external activation receipt has seven ordered phases:
retained-admission, packages, units, nginx, activation, health and
install-state. It publishes each intent before effects and admits a
pending phase only from independently complete readback. Incomplete
or unknown effects are frozen for explicit reconciliation; no automatic
start, migration, package mutation or destructive replay is used.

The new host receipt binds the retained configuration, account,
directories, DB and TLS, the newly sealed release and the new immutable
install plan with no package actions. Package closure is re-admitted
with a no-op package receipt. The original install-state projection is
saved in the protected evidence before any replacement. Before start,
the runtime directory layout and socket admission are checked; units
and the current pointer are reconstructed with the existing no-replace
publisher. Nginx uses the existing certificate/key and canonical
renderer. The rendered bytes must equal the uninstall-time site
digest, and configuration validation must pass. A changed renderer or
network layout that changes those bytes refuses the activation rather
than implicitly modifying the proxy. The existing target activation
path runs without the migration unit; HTTPS GET health does not use
the original seed password. No DB provisioning, seed or secret
rotation is performed.

After verified health and projection, the new immutable transaction
records operation retained-reinstall and its actual seven phases.
Normal admission remains blocked by the active uninstall evidence
until the complete protected archive is atomically renamed without
replacement to a sibling addressed by the STAGED receipt SHA-256.
Subsequent committed-install admission verifies the archived stage,
activation, original uninstall inventory, all historical release seals
and original projection. The new epoch uses the active bundle as its
original signed artifact; earlier lifecycle receipts are not rewritten
or silently merged into the new version list. Any altered prior proof
or unknown archive content fails closed.

The local Native contract regression passed 676 distinct cases:
264 installer, 383 upgrade (206 standalone and 177 linked) and 29
bundle cases. Linked fixtures cover dedicated and external retained
activation, completed-effect reconciliation, unknown activation
refusal, projection/archival interruption, drift and new-epoch
admission and next uninstall planning. The pre-existing pending
fixture's local-variable collision was fixed using exact candidate
evidence; its pending-state refusal assertions are unchanged.
Systemd, nginx, package and database callbacks in retained activation
tests are controlled adapters; filesystem publication uses temporary
trees. Real Ubuntu Noble lifecycle qualification and public effect
activation remain pending.

### WP-I-D first hosted qualification batch

The branch-scoped `.github/workflows/native-install.yml` implements
the first part of §13.1/13.2 without changing the public installer
effect gate or the general product release approval contract.
The named Native Installer development lane is the only automatic
push trigger; the manual trigger is restricted to that same lane.
This is an internal candidate qualification workflow, not a release
candidate freeze, deployment, publishing workflow, or replacement
for the separately required browser and Full User E2E.

The contract job checks the existing native contracts and new CI
artifact handoff contracts. The alongside-initial job builds in its
own disposable hosted VM using the exact checkout,
committed runtime lock, existing private frontend package access,
Rust release wheel, vendored first-party security wheel, component
inventory and authenticated Noble APT snapshot 20261215T000000Z.
It constructs complete unsigned versions 0.0.1 and 0.0.2 from the
same exact commit as the first §13.2 N-1 test pair, then signs them
only with a newly generated, run-local Ed25519 test key using the
fixture publisher. The private key never enters an artifact. The
repository is currently public, so no complete bundle is uploaded to
Actions artifacts and no private package cache is saved. The bundle
remains in the disposable VM. Its source SHA, run ID, attempt, hashes
and public key pin are checked against distinct build-step outputs.
A retry rebuilds its own complete artifact set. Only sanitized result
fields are written to the job summary. The key pin is a run-local
test trust assertion, not independent production trust.

After the build, the same disposable hosted Noble VM establishes a
sample database in 16/main and an unrelated
nginx site, and verifies both complete signed payloads and embedded
commit before initial install. It compares canonicalized existing
cluster inventory, existing configuration bytes, sample DB checksum
and extra site response around the real install and backup. Only the
product-owned new cluster and site are excluded from that comparison.
It checks two same-version live admissions without changing receipt,
configuration or TLS identities/bytes, actual HTTPS health, the
restricted PostgreSQL role and real online backup. No customer
credential, release key, package token or production host is used
for installed qualification. It uses the internal dispatcher from
test code; public effects remain disabled.

This batch deliberately records `complete_lifecycle_qualified=false`.
It does not substitute for fresh-package installation, upgrade and
rollback, real restore, retained reinstall, uninstall/purge snapshot,
offline egress qualification, external mode, failure injection,
installed functional/Browser/FUE or performance gates. These remain
in the prescribed §13/WP-I-D queue. Do not count the new workflow
or private contract results as actual installed-host PASS before
its exact-head hosted job evidence has been obtained.


### WP-I-D alongside lifecycle continuation and first hosted finding

The dedicated alongside harness now sequences initial admission, online
backup with configuration, N-1 staging/upgrade, explicit rollback,
backup restore, keep-data uninstall, retained reinstall, second
keep-data uninstall, purge and purge-evidence archive. A fixed probe
table belongs only to the disposable dedicated product DB. It records
an initial marker in the actual backup, changes the marker before
upgrade, changes it again after upgrade, then requires rollback to
recover the pre-upgrade value and restore to recover the original
backup value. Each milestone verifies active release admission and the
independent existing cluster/site snapshot before recording PASS.
Retained reinstall must preserve the DB system identifier and database
OID, account, TLS/configuration and backup bytes; purge must remove
only the canonical product resources and preserve packages and
independent fixtures. Test adapters check evidence sequencing and
failure refusal, not actual service or database effects. No output
contains raw configuration or backup contents.

Hosted run 49924108194 (a983c7cceeb6c882f3124b4d8f154a3d547f9a7a):
contract job 153870239478 passed; alongside job 153871274019 stopped
at build-test-bundles, exit 1 from component inventory qualification.
Exact frontend build, Rust wheel and hash-matched Python profile
(56 components) succeeded. Python coverage was true, but license
metadata was absent for datarelay-dataplane and
datarelay-onprem-security; ten @datarelay-labs Foundation npm
components also lacked license metadata. The host installation step
was skipped. No actual installed-host scenario passed.

The Control-owned Rust wheel now points to the existing repository
LICENSE in its project metadata; this preserves rather than changes
the existing terms. Actual wheel build/metadata verification is
required on the new hosted candidate. The Foundation RC50 wheel and
ten npm packs are exact immutable inputs from source HEAD
746e0a78f8dba782c00eba675099f24f647f1f09. Their archive metadata lacks
license declarations; the source root inventory has no LICENSE and
the exact LICENSE lookup returned 404, and recursive source tree
inventory contained no license/notice file. Foundation Work Packet
#22 separately requires owner approval for license/distribution
metadata. The consumer's private
handoff permission does not itself establish license metadata.
Historical finding only; superseded for the private hosted test lane by the owner scope correction below. Strict release inventory is unchanged. Actual installed-host qualification,
fresh/external/offline, failure injection, functional/performance
and the existing product acceptance gates remain pending.


### WP-I-D independent PostgreSQL and additional hosted scenarios

Historical build observation: Hosted run
49925664911 on 7663db41 passed the contract job, but the Wheel build
failed before SBOM qualification because Maturin rejects a license file
outside the native metadata root. The crate now contains a byte-identical
copy of the existing Control LICENSE, with a drift assertion. This is
not a change of license terms and does not resolve the Foundation
dependency. The new Wheel and metadata must be verified by CI.

The branch-scoped workflow now exposes fixed manual scenario choices
alongside, fresh, external-db and offline. Each invocation builds its
own signed test-only candidate in its disposable VM; no full product
bundle is uploaded. Default push qualification remains alongside.
The fresh case only admits the exact empty runner 16/main cluster,
default nginx layout and allowlisted package removal simulation before
preparing the fresh VM. It requires actual server-package installation,
only the new 16/drcontrol cluster, HTTPS and unchanged same-version
receipt observations. It is never run against a shared dev host.

The external case provisions a dedicated test database and restricted
role in the runner's local 16/main as the externally managed server.
A protected generated URL is used only by the internal qualification
dispatcher. It verifies actual installation without creating
16/drcontrol, then requires unchanged database system identifier, OID,
role identity, restricted flags, extension, revision and probe after
uninstall and purge. The generated DBA handoff is not executed. Shared
packages and unrelated fixtures must remain unchanged.

Offline uses the dedicated systemd scope, the canonical cgroup socket
match and one privately named nftables table. The fixed TEST-NET positive
control must increment the named counter before reset; thereafter all
non-loopback installer socket output is dropped and counted. The rule
binding and zero counter must survive install, upgrade and uninstall
before recording offline PASS. Only the owned table is removed; there
is no global firewall reset. This qualifies installer processes and
their descendants, not network isolation of separately started product
daemons. Actual scope/kernel compatibility remains an installed-host
test, not an assertion from mocked counter contracts.

A separate pg-nonsuperuser job is independent of the complete bundle
build and uses the existing private PostgreSQL 16 cluster fixture.
It validates the actual restricted-role migration, extension-negative
control and read-only external preflight/reuse controls without
publishing packages or modifying the shared development host. Contract
tests validate new scenario ordering, refusals, evidence and counter
semantics; they do not establish any actual fresh, external, offline
or alongside installed-host PASS. The failing-migration signed
test-only candidate, installed functional attach, Browser/FUE and
performance gates remain pending.


### WP-I-D fault boundaries and installed runtime attach

Hosted run 49928789922 at 3074a222 completed both the native contract
job and the independent pg-nonsuperuser job successfully. The latter
recorded PG_NONSUPERUSER=PASS using actual PostgreSQL 16 in its own
unprivileged cluster, including full migration, restricted role and
negative extension/reuse admission controls. This is not a full installed
host PASS. The same run built and imported the Rust Wheel, but the
legacy License field assertion failed before SBOM. The Control crate
now declares a PEP 639 LicenseRef for its existing license and includes
the exact LICENSE via license-files; the new installed-wheel check
requires both metadata and byte-identical license text. Foundation
metadata and all inventory gates remain unchanged.

The pre-migration-failure and migration-failure scenario choices are
distinct. A process-local pre-migration fixture invokes the real switch
adapter, then injects a failure only after its confirmed return. Exit
5 must be backed by the terminal rollback receipt, original pointer,
unchanged DB system identifier and OID, original probe, configuration,
TLS and alongside fixture. This is not a simulated success adapter.

For migration-failure, the complete normal candidate must first pass
the canonical artifact build, including SBOM. A separate private
unsigned derivative adds a single new Alembic revision with a deliberate
exception and regenerates both checksum inventories; original unsigned
bytes are unchanged. The ephemeral signature and run provenance bind
this variant, which normal qualification refuses. No fault file is
added to production source migrations or an installed sealed tree.
The installed migration unit must actually report the intended exception.
The existing safety contract takes precedence over automatic destructive
rollback after possible migration: exit 6, preserved receipt and no
automatic replay. The fixture explicitly acknowledges only the failed
migration unit state without replaying it, then runs the digest-bound
recovery plan, safety backup, explicit restore and resource completion.
Final evidence requires source health, original probe/configuration/TLS,
unchanged alongside fixture, same cluster identifier, new dedicated
database OID and terminal verified reversal. The §13.2 automatic rollback
case is therefore split at the durable migration boundary. No weaker
post-migration automatic rollback is introduced.

The functional-attach choice installs a normal signed dedicated candidate
and uses the existing e2e/native-runtime shell entrypoint with
--attach-url and --attach-env. Attach admits only the canonical hosted
loopback HTTPS endpoint, protected installed configuration, exact
committed release and sealed file identity, and an empty fixture catalog.
The public API driver uses explicit TLS trust with no proxy or redirect;
its DB observations run read-only. It starts only its loopback fixture
listeners, not a database, migration, seed, API or scheduler. The existing
23-event five-route wire oracle, checkpoint, logs and metrics checks are
unchanged. API/scheduler MainPID and InvocationID plus original lifecycle
receipts must remain identical. The test rotates only the disposable seed
administrator as part of the existing scenario. Fixture CA and private
evidence remain in the disposable VM; only sanitized counts and run
identity reach the job summary.

The new scenario contracts run without Foundation redistribution
approval. The signed failure bundle and installed attach scenarios
remain NOT RUN until a complete qualified product bundle is available.
Browser Surface Reconciliation, Full User E2E and standalone native runtime
performance remain separate pending gates.


### WP-I-D browser environment preflight

Hosted run 49930226223 on 707660f2 completed the contract and the
independent PostgreSQL non-superuser jobs successfully. The rebuilt
Control wheel passed its exact license metadata/content check, and
SBOM validation now reports only the previously deferred Foundation
security wheel and ten npm components. No installed-host scenario
ran. The owner-deferred dependency and all inventory gates remain
unchanged.

The new browser-preflight scenario admits the exact signed dedicated
candidate and supplies only its public TLS certificate to a separate
non-root Chromium step. It uses a private runner HOME/NSS trust
database, not a system trust change or ignored HTTPS errors. The
machine observation requires the installed login controls and
exact-HEAD readiness through the real browser. It does not sign in,
mutate product state, execute network settings, attest a full contract
read or count any BFS/FUE scenario as PASS. The CI VM is discarded at
job end; it cannot be presented as a persistent interactive audit
environment.

Actual Browser Reconciliation and Full User E2E require an exclusively
owned installed HTTPS audit environment, full read of their respective
canonical contracts, an ACTIVE audit packet, real persona-led browser
actions including network/HTTPS settings, mandatory scenario ledgers,
cleanup and same-HEAD final evidence. Reuse existing user-lifecycle
support assets. The machine preflight is not a substitute for those
gates. Do not start an audit or create a competing release workstream
while its installed candidate is unavailable.

### WP-I-D remaining native-only work (owner scope correction, 2026-12-17)

The comparative deployment development is removed from the current
roadmap, including its code, unpublished work, tests, CI registration,
relative performance criteria and pending baseline orchestration.
Do not recreate it on continuation. The remaining work is native
lifecycle execution, installed functional attach, actual Browser
Reconciliation and Full User E2E, native-only performance measurements
under section 13.4, and native operator documentation. The public effect gate remains unchanged. No installed-host qualification is claimed from contract
tests alone.


### Native operator documentation checkpoint (2026-12-17)

The five candidate guides under docs/deployment/native-*.md now
describe trusted bundle verification, platform and fresh admission,
status/history and recovery planning, backup and restore preservation,
retained uninstall/reinstall and purge boundaries, offline admission
and the installed HTTPS surface. The documentation index and authority
map identify the corrected native-only WBS. Public effectful commands
are intentionally not documented as executable today; actual effects
remain restricted to qualification. The marked native-e2e command
blocks use the current public shell wrappers and argument contract.
The documentation contract exercises these argument shapes and the
real fail-closed missing-bundle path, not successful host installation.
Positive installed-host command observations and the final public
operator procedures must be qualified before release. Native-only
performance measurements, actual Browser Reconciliation and Full User
E2E are still outstanding.


### Native-only performance fixture checkpoint (2026-12-17)

The native_soak.py fixture is specific to section 13.4. It contains
a loopback-only synthetic HTTP source and receiver and a raw observation
reducer. The selected initial workload is 3,000 burst source events
and 10 EPS for 1,800 seconds (18,000 additional events) across five
routes. These are test workload parameters, not a throughput ceiling or
a new minimum performance requirement. The source emits unique event
identities and the receiver validates representative payload fields.
Duplicate receipts are preserved. The reducer requires every per-route
receipt, zero failures, scheduled source offers within the observation
tolerance, at least 1,800 seconds of continuous work, and bounded
resource sample gaps. It calculates burst source EPS, per-delivery
latency p50/p95/p99, CPU ns per source event, summed service peak memory
and maximum observed RSS growth relative to the soak baseline. The
API/scheduler service identities and counters must be stable; RSS
growth must not exceed 10 percent.

The private contract tests use actual loopback HTTP with synthetic
payloads and virtual timestamps for the 30-minute evidence calculation.
They do not measure a product instance or constitute a wall-clock soak.
The earlier platform refusal was resolved on a normal retry. The
native-soak hosted choice uses the existing exact installed-candidate
admission, pinned HTTPS API, actual API/scheduler systemd CPU/peak
memory and process RSS observations, and read-only checkpoint and
delivery-log evidence. It preserves the original service and receipt
identities. No actual wall-clock product result is claimed until the
hosted scenario succeeds.

### Owner scope correction: private test admission, not release approval

The 2026-12-17 owner instruction removes Foundation license metadata
remediation from the active Control roadmap and its runtime test
prerequisites. Existing pinned components remain unchanged. The
private, ephemeral hosted fixture build now separately evaluates
inventory admission: exact Python lock coverage, the existing
package checksums and all other artifact checks remain required.
Only the known missing metadata for the pinned security wheel
0.10.0.dev0 and ten named RC50 npm components is admitted; new
missing entries or changed versions fail. All missing declarations
remain visible in the SBOM and the strict component qualification
verdict remains false until the real metadata is complete. The
test-only artifact has an explicit non-release marker and is accepted
only under the test publisher and fixture release identity. No
production signing, publication, license assignment, public effect
activation or release approval is performed. The regular bundle
builder and strict release inventory remain unchanged in default
behavior. This is a test execution scope decision, not a declaration
of redistribution rights.

Next native roadmap work: run exact signed private lifecycle scenarios,
native functional attach and native soak; then actual Browser
Reconciliation and Full User E2E, positive operator evidence, and
public effect activation only after qualification and separate release
approval. Do not reopen the removed cross-project metadata task.


### First actual host admission failure — 2026-12-17

Exact candidate 989c4448, hosted run 49937964078: contract and actual
restricted PostgreSQL jobs passed. Both ephemeral signed test bundles
were built and the independent PostgreSQL/nginx fixtures were prepared.
The installed-host job then failed at the initial internal install
dispatch with exit 6, NATIVE_OPERATOR=RECOVERY_REQUIRED
(lifecycle admission failed). No installed-host success or subsequent
lifecycle result is inferred. The previous test artifact admission
restriction is no longer the execution blocker. The original error
detail is intentionally redacted; the root cause is not established
by these logs.

The internal qualification entrypoint now observes scoped failure
events at bundle verification, lifecycle admission and fresh
transaction apply/compensation boundaries. It emits only fixed
phase names, a bounded exception category and allowlisted installer
source file/function/line coordinates. It never records exception
strings, subprocess output, arguments, paths, credentials or locals.
The default public CLI observer is inert. Observer failures cannot
interfere with compensation or change exit codes. Alongside install
and same-version admission use the same evidence-checking dispatcher
as the other scenarios, without exposing result bodies. This is
diagnostic instrumentation, not a fix to the as-yet unconfirmed
host failure or relaxation of host safety. Re-run the exact hosted
candidate and resolve the observed first failed boundary before
starting later lifecycle scenarios. No change to the public effect
gate or product release scope.


### Hosted parent admission diagnosis — 2026-12-17

Exact CI 49940531445 passed the contracts and restricted-role
PostgreSQL job and again built both private signed artifacts. Its
redacted failure location was FreshHost.begin at the call to
protected_dir(ROOT.parent), rejecting the canonical /opt parent
at install_transaction.py line 105. This establishes the actual
failed ownership/mode admission boundary, not the specific original
runner uid/mode (not recorded in that run). No installation transaction
phase was started.

The read-only fresh plan now applies the same protected-parent
check before package simulation; the product never adjusts host
permissions or ownership. For the disposable hosted qualification
fixture only, after exact run/artifact verification and no-existing-
product admission, record the canonical parent uid/gid/mode. Require
a non-linked root-owned directory and stable descriptor identity;
remove only group/other write bits if present. No chown, recursive
permission change, other path change, or change to the production
admission rule. Refuse a foreign-owned or substituted parent. This
fixture preparation is not a host repair instruction. Test contracts
exercise protected, group-writable and world-writable temporary
parents and refusal of a foreign-owned or linked parent. Real hosted
preparation and installed lifecycle success remain to be observed.


### Native operator evidence closure (2026-12-17)

Prior signed disposable BASE lifecycle, functional attach and integrated
native soak succeeded on their recorded predecessor candidates. The
current alongside qualification uses the documented public install dry
run and shell operator read-only commands, not internal substitutes for
those observations. The exact returned plan digest is revalidated by the
existing internal qualification effect, and the initial public history
is independently checked without changing installed ownership receipts.
The retained staging and completed purge receipt are checked through the
public status commands before activation or evidence archival.
The existing sanitized installed-host result is written both to the
GitHub step summary and log, so the measured native-only performance
values and individual lifecycle observations can be recovered by the
operator without uploading private artifacts or raw CLI output. The
public mutation gate, production signing and owner acceptance remain
unchanged. MCP-specific E2E is deferred per the latest owner roadmap.


### Native-focused backend CI migration (2026-12-17)

The existing backend-focused workflow now provisions a private native
PostgreSQL 16 cluster on the disposable hosted runner instead of a
container service. The same non-WireMock selection is retained. The
new runner refuses non-hosted or dirty/mismatched checkouts and occupied
ports, binds an owned empty catalog through a private socket, uses
random SCRAM credentials, isolates stream locks, and stops only its
own cluster. Its test-only superuser is necessary for existing schema
reset/extension tests; product migration remains independently tested
with a restricted role. Historical live Compose-only observations are
skipped explicitly in this lane; static contracts remain. External
fixture skips and the separate full regression remain visible, not
qualified by focused PASS. No production service, permission or
public operator gate changes. The remaining legacy workflows are
not activated as a substitute for native acceptance.

Native WireMock smoke and regression use the same existing 3.9.1
fixture and case selection, with the Maven Central standalone JAR
verified against a committed SHA-256, private copied mapping root and
loopback-only JVM process, sharing the owned PostgreSQL runner. The
selected smoke/regression cases must not skip. Failure reports disclose
only bounded test identifiers without parameter values or exception
content. External S3/SFTP/query fixtures and the legacy full backend
entrypoint remain separate; these checks do not replace them.


Native external source/runtime and full backend CI now reuse the same
private runner, with a second owned PostgreSQL 16 query cluster, existing
pinned MinIO release binary (same digest), and an unprivileged loopback
Paramiko SFTP read-only test server. The shared existing seed data is
extracted without content changes; local fixture file seeding replaces
container copy only in the native lane. SFTP exercises real SSH/SFTP
protocol list/stat/read and denies writes and escapes; it does not claim
OpenSSH-server-specific interoperability. No system accounts, live
services or permissions change. Full pytest retains its existing tests;
external source, runtime and WireMock case groups must have nonzero
actual passes and no skipped/error/failure cases before external fixture
qualification. Historical Compose-specific observations stay distinct.

The current native-only WBS excludes comparative deployment development.
Legacy Compose configuration and image-build checks remain available only
for an explicitly owner-approved manual dispatch; ordinary PR/push
qualification does not launch them. The same automatic shellcheck and
secret-scan jobs remain in the workflow. The actual main-v2 protection
check names (pytest-full, migration-validation, test-and-build,
release-gate-unit) are preserved; no branch protection or authorization
setting is modified. Skipped legacy container jobs are not qualification
evidence for those deployment paths.

Native full CI #50068602263 observed all 74 external fixture cases
passing (source 20, runtime 21, WireMock 33). Its remaining failures
include the new runner's test environment mismatch: the existing visible
seed admission permits the established pytest port 55441, not 55796,
and the APT and sealed release mode contracts require the usual 022
pytest-process umask. The runner now selects the already admitted port
with the existing occupied-port refusal, keeps its private state and
evidence parents 0700, and scopes 022 only to pytest. No product mode,
seed guard, package admission or runtime permissions are relaxed. Full
CI must still demonstrate the correction; the 19 failures are not
closed by targeted reproduction alone.


### Native installed performance evidence (2026-12-17)

[Hosted native soak 50069553671](https://github.com/datarelay-labs/datarelay-control/actions/runs/50069553671)
completed successfully in all three jobs (installer contracts: 1,098
passed with one warning; restricted PostgreSQL migration; actual installed
BASE scenario). Exact measured commit:
`5a3bc8f6b0e6a1d6ddc31afb9135d0cc77e56f0d`; test-only signed bundle
SHA-256 `81828b80575bec3a2aceb1550d4c84d0af0f2af2e10abf72b0ed803ce40893cb`.
The sanitized installed-host result records:

| Measure | Observed |
|---|---:|
| Source events / routes / deliveries | 21,000 / 5 / 105,000 |
| Missing / duplicate / failed deliveries | 0 / 0 / 0 |
| Burst source EPS | 29.513670703390684 |
| Sustained offered EPS / duration (s) | 10 / 1800.920895707 |
| Delivery latency p50 / p95 / p99 (ms) | 167.888397 / 320.308924 / 420.205068 |
| CPU ns per burst source event | 2896912.3333333335 |
| Summed service peak bytes | 428490752 |
| RSS growth fraction | 0.01048752206441702 |
| Resource samples | 941 |
| Final checkpoint / same services | verified / true |

The observation SHA-256 values are retained in the linked sanitized
CI result. Section 13.4's exactly-once and RSS-growth conditions passed
on that installed test candidate. The measured burst rate is not a
capacity ceiling or a comparative performance claim. The result explicitly
retains `complete_lifecycle_qualified=false`; it is not a strict release
artifact, formal Browser/FUE result, or qualification of optional MCP.
Subsequent integration changes through `e06eaa16` touch only test harness,
contract, documentation and engineering test metadata; the observed
product code is unchanged. The final common-HEAD qualification and
owner release authorization remain distinct. Browser reconciliation and
Full User E2E must pass at the same exact HEAD before candidate freeze.


Native backend PR checks use GitHub's normal synthetic merge checkout.
For PR #476 at head `4b3fe5987ce7802c56b01056c003800f950b19b2`,
base `d909b32ae61360bf7a34490cfab0d2803cc2b193`, the observed checkout
was `3824d030b2df32a7f7213cac6f3d70fcdb6578c2`. Both head and merge
commit have tree `8e4d17632dc5b1b17607f805a3963f24961e18f0`, as
verified against the GitHub commit record and local Git. The runner
records its actual admitted checkout SHA and tree in bounded reports;
PR run metadata alone is not exact-checkout evidence. Tree equality
proves source-content parity, not equality of commit-bound provenance.
The final same-HEAD browser and release gates remain distinct.


### Native release-profile validation path (2026-12-17)

The existing reusable Engineering System release profile now points to
`run-native-release-validation.sh` for setup, full backend qualification,
smoke and operational regression. The existing two operational passes
remain required and each invocation owns a fresh native fixture/evidence
root. The ordinary CI runner continues to admit its actual `GITHUB_SHA`;
the explicit reusable release lane instead binds the already-authorized
`EXPECTED_SHA` to the separate clean `candidate` checkout, exact repository,
workflow, phase and hosted context. Neither path authorizes a release.
The setup command is for the disposable hosted Ubuntu 24.04 x86_64 runner
only and requires existing PostgreSQL 16 and Java; no developer-host
provisioning, container fallback or shared database is selected. Rust
checks, license policy, frontend validation, artifact/provenance and both
mandatory exact-head user gates remain.

Post-release public smoke no longer falls through to historical container
build/start/cleanup. `scripts/native-install/public-smoke.py` is a read-only
observer for an independently authorized installed strict BASE release.
It reuses the existing signed bundle verifier and read-only `status`
admission (original bundle plus active upgrade bundle when applicable),
independently pinned active artifact digest and publisher key, strict
component inventory, exact signed build identity, and the recorded local
TLS authority. It checks the actual public `/health/live`, `/health/ready`
and `/health` responses, including live source digest, with unchanged
installed status before and after. No login, installation, repair, service
activation, arbitrary remote endpoint or privilege escalation is performed.
The caller must already have the privileges required by existing native
status admission. The generic hosted post-release workflow currently does
not provide the installed strict artifact, trust inputs or privileged
installed-host context. It therefore fails closed unless these are
independently supplied in a separately authorized context; the private
signed test-only BASE bundle cannot be used as release smoke evidence.
The actual installed-host post-release invocation, strict artifact
qualification and owner release approval remain outstanding.

The command accepts explicit `--expected-sha`, `--expected-artifact-sha256`,
`--bundle`, `--trusted-public-key`, `--expected-public-key-sha256`,
`--expected-publisher`, optional `--active-bundle` for an upgraded
installation, and the existing optional protected
`--database-url-file` for external mode. The release wrapper forwards only
explicit independently provided `GDC_NATIVE_SMOKE_*` inputs and does not
obtain trust material or elevate itself. Contract tests do not exercise a
live release.

The source archive hash in the reusable qualification profile is source
provenance, not the strict native distribution hash. Neither that hash
nor these contract tests close the separately required signed bundle and
component inventory gate. The actual installed-host smoke is not runnable
with only a source checkout. No signing, release dispatch or installation
was performed for this implementation.


### Native operations profile

The active `.engineering/project.yaml` operations commands select the
Native profile rather than historical Compose startup, shared catalog
reset or legacy upgrade/restore. `operations-profile.sh health` reuses
the existing public authenticated `status` operation, requiring the
already-authorized installed host and explicit original bundle and
independent publisher trust inputs described in the install guide. The
optional active bundle and protected external database URL file retain
the original public contract. No implicit elevation occurs. Only the
actual `ALREADY_INSTALLED` unchanged result qualifies health.

The profile's backup, upgrade and rollback entries deliberately return
`NOT_QUALIFIED` with nonzero exit until the existing public lifecycle
effect gate is independently qualified and authorized. A plan is not
a backup or upgrade, and a historical private fixture PASS is not an
operator authorization. The restore-test entry runs the existing real
PG16 backup/restore test only on a clean exact-commit unprivileged
disposable hosted runner with native binaries already installed. It
requires the sole named test to pass without skip, retains raw evidence
privately, and emits bounded results. This is not a full installed-host
restore scenario or a release. No production host, shared database,
new system package or container is required by the implementation.

The isolated real restore test is connected to the existing required
`pytest-full` job after the native full suite and to the exact-candidate
release qualification command once, not repeated in the two operational
regressions. Required check names are unchanged. Local contract tests do
not establish its hosted execution result.

The real PostgreSQL restore fixture keeps its Unix socket in a short,
owner-only temporary directory independent of the hosted runner evidence
path and pytest test name. This avoids Linux sockaddr_un path-length
failures without relocating data, weakening admission, or exposing the
private log. The bounded restore report records the named case outcome
and pytest exit code without emitting raw fixture output.
