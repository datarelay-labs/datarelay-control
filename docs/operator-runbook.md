# Operator/Developer Runbook (Local)

## Purpose

This runbook describes how to run the backend and frontend locally as separate processes.

## Active Native installation and operations

The Native qualification roadmap uses Ubuntu 24.04, systemd and PostgreSQL 16. For an independently admitted Native installation, use the [Native install guide](deployment/native-install-guide.md), [Native backup and restore](deployment/native-backup-restore.md), [Native upgrade and rollback](deployment/native-upgrade-rollback.md), and [Native nginx operations](deployment/native-nginx.md). The engineering operations profile invokes the existing signed read-only status admission for health and the real isolated hosted PostgreSQL restore fixture for restore testing. Public backup, upgrade and rollback effects are not yet authorized or released; their profile commands refuse rather than falling back to legacy deployment. The historical Docker and local development procedures below are not the Native deployment path and must not be selected automatically. Container startup requires separate explicit owner approval.

## Historical Docker: platform stack vs development validation lab

These are **different** workflows (different Postgres databases and different seeding):

| Goal | Start with |
| --- | --- |
| Production-style stack (nginx + API + `gdc` DB) | `docs/docker-platform.md` |
| `[DEV VALIDATION]` lab entities + `gdc` + WireMock | `./scripts/dev/start-platform.sh` — see `docs/testing/dev-validation-lab.md` for the older standalone lab |

Canonical side-by-side table and troubleshooting: **`docs/local-docker-workflow.md`**.

## Historical Compose release candidate installs and upgrades

English operator guides for scripted installs, upgrades, backups, TLS, and RC verification live under **`docs/deployment/`** (for example `install-guide.md`, `upgrade-guide.md`, `backup-restore.md`, `release-checklist.md`, `https-reverse-proxy.md`, **`uvicorn-gunicorn-production.md`**). Operational retention guidance: **`docs/operations/retention-policies.md`**. Release automation scripts are under `scripts/release/` (see `specs/038-release-candidate-deployment/spec.md`). Non-destructive retention helpers: **`scripts/ops/`**.

## Platform Reverse-Proxy Ports

For the Docker platform stack, browser ports are configured in `.env`:

```env
GDC_HTTP_PORT=18080
GDC_HTTPS_PORT=18443
GDC_PUBLIC_HTTPS_PORT=18443
```

Change the values directly in `.env` or through the Administrator-only `PUT /api/v1/admin/network-settings` API. The API persists the values and returns `restart_required=true`; it does not restart containers. Apply the Docker port binding change with:

```bash
docker compose -f docker-compose.platform.yml up -d --force-recreate reverse-proxy
```

## Architecture Reminder

- Backend: FastAPI runtime API server
- Frontend: separate Vite app under `frontend/`
- FastAPI static frontend serving is out of scope

## Prerequisites

- Python environment for backend dependencies
- PostgreSQL running locally or reachable by `DATABASE_URL`
- Node.js 20+ for frontend

Node example for this host:

```bash
export PATH=$HOME/.nvm/versions/node/v22.18.0/bin:$PATH
```

## Backend Startup

Backend requires PostgreSQL. SQLite fallback is not supported.

Use the backend startup command already documented in the repository root README:

```bash
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

If your team uses a different wrapper command, keep the same app target and environment config.

## Frontend Startup

Run frontend separately:

```bash
cd frontend
npm install
npm run dev
```

API base URL defaults and override behavior are documented in `frontend/README.md`:

- Vite env (`VITE_API_BASE_URL`)
- local UI override (browser localStorage-backed)

## Focused Validation Commands

Backend smoke only:

```bash
pytest tests/test_runtime_save_smoke_endpoint.py tests/test_runtime_ui_smoke_endpoint.py
```

Frontend validate:

```bash
cd frontend
PATH=$HOME/.nvm/versions/node/v22.18.0/bin:$PATH npm run validate
```

## Safety Notes

- Preview flows are preview-only.
- StreamRunner owns runtime transaction semantics.
- Checkpoints are backend runtime-owned and update only after successful destination delivery.
- `delivery_logs` stores committed runtime outcomes only.
- `run_failed` is logger-only.


---

<!-- DATA RELAY CONTROL NATIVE MCP — OWNER DIRECTION 2026-12-12 -->

## Planned MCP operations

Native MCP is not a currently qualified service. Future runbook work must document supported client connection/authentication, health, diagnostics, bounded sampling and test send, disable/recovery, audit and verification of independent Stream runtime. Use existing operations procedures until implementation is verified. [Target contract](architecture/DATA-RELAY-CONTROL-NATIVE-MCP-CHARTER.md).
