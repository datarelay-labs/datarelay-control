# Fresh install (GA v1.0.2)

> **Production install path is changing (2026-12-12).** The Docker production install described here is frozen: it keeps working and stays compatible, but receives no new development (security fixes only). The native, systemd-managed install for Ubuntu 24.04 LTS is designed in [Native Linux Install](../architecture/native-linux-install.md) and is pending implementation. Docker remains the development and CI test infrastructure.

This guide covers installing the platform on a **clean Ubuntu 24.04** server using Docker Compose and `scripts/release/install.sh`. It complements `docs/deployment/https-reverse-proxy.md` and `docs/operator-runbook.md`.

## One-command local qualification install

On a fresh server with Git only, the default installer uses the loopback-oriented local qualification stack:

```bash
git clone https://github.com/datarelay-labs/datarelay-control.git datarelay-control
cd datarelay-control
git checkout v1.0.2
chmod +x scripts/release/*.sh
./scripts/release/install.sh
```

For an externally reachable production deployment, use the production HTTPS compose contract shown below instead of relying on the default local stack.

No separate Docker install, volume creation, or network creation is required. `install.sh`:

1. Installs **Docker Engine** and the **Compose v2 plugin** on Ubuntu 24.04 when missing (`scripts/install-docker-ubuntu2404.sh` via `sudo`).
2. Verifies the Docker daemon is running and the current user can run `docker` (if not, prints `newgrp docker` and exits).
3. Validates host memory, disk, and the host ports actually published by the selected compose contract: local platform HTTP/HTTPS/PostgreSQL ports, or production HTTPS **GDC_ENTRY_HTTP_PORT** / **GDC_ENTRY_HTTPS_PORT** only.
4. Creates `.env` from `.env.example` when `.env` is absent (never overwrites an existing `.env`) and adds missing reverse-proxy port defaults.
5. Validates required `.env` keys (`POSTGRES_*`, `DATABASE_URL`) and reverse-proxy port values.
6. Starts PostgreSQL (compose volume **`gdc_platform_postgres_data`**, catalog **`gdc`**, role **`gdc`**).
7. Runs `alembic upgrade head` and admin seed using the production safety rules in `app/db/seed.py`.
8. Starts API, frontend, and reverse-proxy; verifies `/health` and `POST /api/v1/auth/login` via the proxy.

Pre-flight static checks (no Docker required):

```bash
./scripts/release/validate-clean-install.sh
```

## Preconditions

- **Ubuntu 24.04** for automatic Docker installation (other distros: install Docker Engine + Compose v2 manually).
- Repository checkout on the target host.
- **PostgreSQL only** — SQLite is not supported.
- No host Rust or Python toolchain is required: `docker/Dockerfile.api` compiles the Rust data plane (`datarelay-dataplane`) in a builder stage and the runtime image contains only the resulting wheel. The first image build downloads the pinned Rust toolchain image and crates, so it takes several minutes longer than later (cached) builds. See `docs/development/native-dataplane-build.md`.

## Compose stack

| Goal | `GDC_RELEASE_COMPOSE_FILE` |
|------|----------------------------|
| Default platform / local qualification (DB host **55432**, UI **18080** / **18443**) | `docker-compose.platform.yml` (default) |
| Production-style HTTPS (no DB/API on host) | `deploy/docker-compose.https.yml` |

The default platform compose is deliberately a **development/lab security profile**: it pins
`APP_ENV=development` and `REQUIRE_AUTH=false` even when the root `.env` is production-oriented.
Use it for local qualification on loopback/private test hosts. Repository public-smoke uses
`scripts/release/public-smoke.sh`, which runs this same development/lab topology with disposable
container/network/volume names, isolated loopback ports, a dedicated env file, exact build-identity
verification, and automatic cleanup so an existing `gdc-platform-*` stack is not reused or replaced.
For any externally reachable production deployment, use `deploy/docker-compose.https.yml`, which
pins `APP_ENV=production`, requires authentication, and fail-closes on insecure secrets.

Example production HTTPS install:

```bash
export GDC_RELEASE_COMPOSE_FILE=deploy/docker-compose.https.yml
export GDC_INSTALL_GENERATE_TLS=1
# Production defaults are HTTP 80 / HTTPS 443.
# For an existing .env, keep the public redirect port aligned with the entry HTTPS port.
export GDC_PUBLIC_HTTPS_PORT=443
# Optional non-privileged override:
# export GDC_ENTRY_HTTP_PORT=18080
# export GDC_ENTRY_HTTPS_PORT=18443
# export GDC_PUBLIC_HTTPS_PORT=18443
./scripts/release/install.sh --build
```

For this compose contract, the installer validates only the published HTTP/HTTPS entry ports; PostgreSQL and API are internal-only and are not treated as required host ports. When the installer creates a fresh `.env`, it automatically aligns `GDC_PUBLIC_HTTPS_PORT` with the selected production HTTPS entry port. Existing operator-owned `.env` files are preserved, so custom deployments must keep those two values aligned explicitly.

## Ports and data

| Contract | HTTP | HTTPS | PostgreSQL host port | Database |
|---|---|---|---|---|
| Local qualification `docker-compose.platform.yml` | **18080** (`GDC_HTTP_PORT`) | **18443** (`GDC_HTTPS_PORT`) | **55432** | `gdc` / `gdc` |
| Production `deploy/docker-compose.https.yml` | **80** (`GDC_ENTRY_HTTP_PORT`) | **443** (`GDC_ENTRY_HTTPS_PORT`) | **none** | `gdc` / `gdc` |

The local platform stack uses compose-managed volume `gdc_platform_postgres_data`. The production HTTPS stack uses its own internal PostgreSQL volume and does not publish PostgreSQL or API ports to the host.

Set strong values in `.env` before exposure: `POSTGRES_PASSWORD`, `JWT_SECRET_KEY`, `SECRET_KEY`, `ENCRYPTION_KEY`, `GDC_PROXY_RELOAD_TOKEN`.

## Changing browser ports

The platform compose file reads the published reverse-proxy ports from `.env`:

```env
GDC_HTTP_PORT=18080
GDC_HTTPS_PORT=18443
GDC_PUBLIC_HTTPS_PORT=18443
```

To change them, edit `.env` (or call the admin API under `/api/v1/admin/network-settings`), then restart the reverse-proxy mapping:

```bash
docker compose -f docker-compose.platform.yml up -d --force-recreate reverse-proxy
```

Port changes do not auto-restart containers. The admin API returns `restart_required=true` after updates.

## Initial administrator

- Username: **`admin`**
- Default password: **`admin`** when **`GDC_SEED_ADMIN_PASSWORD`** is unset.
- Custom password source: **`GDC_SEED_ADMIN_PASSWORD`** in `.env` or the environment (minimum 8 characters).
- First login requires a password change in both cases.
- Repeated bootstrap is create-only for existing `admin` users and does not reset credentials.

## Legacy `gdc_test` / `datarelay` volume notes

Older development installs may still use Docker volume **`gdc-platform-test_gdc_test_postgres_data`** or **`datarelay_postgres_data`**. New installs do **not** reference those volumes.

The old catalog rename helper is kept for legacy recovery only:

```bash
GDC_RENAME_DB_USER=gdc ./scripts/release/rename-catalog-gdc-test-to-datarelay.sh
```

See `docs/deployment/backup-restore.md` before major changes.

## Docker group note

After automatic Docker install, if `docker info` fails for your user, run:

```bash
newgrp docker
./scripts/release/install.sh
```

## Safety

- `install.sh` is idempotent: safe to re-run; does not run `docker compose down -v`, delete volumes, or truncate tables.
- Development validation lab stacks remain in `docker-compose.dev-validation.yml` / `docker-compose.test.yml` — not started by `install.sh`.

## Next steps

- Upgrades: `docs/deployment/upgrade-guide.md`
- Backups: `docs/deployment/backup-restore.md`
- Release verification: `docs/deployment/release-checklist.md`
