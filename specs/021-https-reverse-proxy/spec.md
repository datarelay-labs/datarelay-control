# 021 HTTPS reverse proxy runtime

## Purpose

Deliver real browser HTTP/HTTPS behavior controlled from **Admin Settings → HTTPS**, using an **nginx** reverse proxy as the single entrypoint while the FastAPI process stays on plain HTTP internally.

## Goals

- Default **HTTP only** until HTTPS is explicitly enabled in Admin Settings.
- When HTTPS is enabled: generate or reuse PEM material, render nginx config, optional HTTP→HTTPS redirect **only** when the TLS listener is healthy (otherwise keep HTTP reachable).
- Automatic **HTTP fallback** if TLS reload fails (never brick the UI).
- Preserve **JWT/session** behavior (no auth architecture changes).
- Do **not** touch StreamRunner, checkpoints, or Validation Lab isolation.

## Non-goals

- Let’s Encrypt / ACME, syslog TLS, OAuth/SAML, distributed sessions.

## Runtime

- `PUT /api/v1/admin/https-settings` updates DB, writes TLS files (with PEM backup) and requests the nginx change through the native nginx apply protocol (`docs/architecture/native-linux-install.md`, section 9.4): a privileged systemd helper renders the product drop-in, runs `nginx -t` and reloads the host nginx only when safe.
- `GDC_TRUST_PROXY_HEADERS` enables `ProxyHeadersMiddleware` so `X-Forwarded-Proto` reflects browser scheme.

## Deployment

Host nginx on a native Linux install manages only `/etc/nginx/conf.d/datarelay-control.conf`; the API listens on loopback. Operator guide: `docs/deployment/native-nginx.md`. 2026-12-23 owner decision: Docker is removed from the product, deployment, development, test and CI. Native Linux is the only supported path.
