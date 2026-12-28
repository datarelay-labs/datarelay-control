# Production Checklist — Data Relay OSS v1.0.2 GA

Use this checklist before exposing Data Relay to production traffic.

---

## Security & transport

- [ ] **HTTPS enabled** — terminate TLS at the native host nginx (`docs/deployment/native-nginx.md`)
- [ ] **Reverse proxy** configured with trusted headers (`GDC_TRUST_PROXY_HEADERS=true`)
- [ ] Default **admin password changed** on first login
- [ ] **JWT_SECRET_KEY** (JWT signing secret) set to a strong random value (≥ 32 characters; not a known placeholder)
- [ ] **SECRET_KEY** and **ENCRYPTION_KEY** set to unique production values (≥ 32 characters)
- [ ] **GDC_PROTECTION_HASH_SALT** set to a unique value (never the placeholder)
- [ ] **REQUIRE_AUTH=true** and **AUTH_DEV_HEADER_TRUST=false** (`APP_ENV=production` fail-closes otherwise)
- [ ] The native env file (`/etc/datarelay-control/datarelay-control.env`) holds the secrets above; `APP_ENV=production` fails closed on missing or placeholder values

Required production env (native env file):

| Variable | Notes |
|----------|--------|
| `DATABASE_URL` | Restricted, non-superuser application role |
| `JWT_SECRET_KEY` | HS256 signing material |
| `SECRET_KEY` | Platform secret fallback / general signing |
| `ENCRYPTION_KEY` | Credential encryption material |
| `GDC_PROTECTION_HASH_SALT` | Protection HMAC salt |

The native installer generates these secrets for a new env file.
---

## Database

- [ ] **PostgreSQL 16** — the dedicated `16/drcontrol` cluster or an approved external PostgreSQL 16 server
- [ ] **Backup schedule** defined (`docs/deployment/native-backup-restore.md`)
- [ ] **Restore tested** on a non-production instance
- [ ] Host pytest catalog **`gdc_pytest`** never used as production `DATABASE_URL`

---

## Email & notifications

- [ ] **SMTP_ENABLED** set according to deployment policy (`false` until SMTP backend is configured)
- [ ] Governance notification channels configured under **Governance → Notifications**
- [ ] Email recipients verified in non-production first

---

## Webhook delivery

- [ ] **WEBHOOK_TIMEOUT** tuned for your network (default `10` seconds)
- [ ] Destination webhook URLs use HTTPS where possible
- [ ] Receiver endpoints accept platform payload format
- [ ] Credential rotation schedule for webhook auth headers / API keys

---

## Credential rotation

- [ ] Platform admin passwords rotated on schedule
- [ ] Connector source credentials stored encrypted; rotate per vendor policy
- [ ] Destination authentication tokens reviewed quarterly
- [ ] JWT secret rotation procedure documented (requires re-login for all sessions)

---

## Runtime & operations

- [ ] **ENABLE_DEV_VALIDATION_LAB=false** in production `.env`
- [ ] **APP_ENV=production**
- [ ] Log retention and partition maintenance reviewed (`GDC_DELIVERY_LOG_RETENTION_DAYS`)
- [ ] Monitoring access restricted via RBAC
- [ ] Support bundle procedure documented (`docs/admin/support-bundle.md`)

---

## OSS release surface

- [ ] Frontend built with **VITE_OSS_RELEASE_MODE=true** (the native release frontend build)
- [ ] Internal validation lab and connector catalog URLs not linked from operator docs

---

## Pre-release exhaustive user gates — mandatory

The final release candidate is selected only after the two exhaustive user gates are clean on the **same exact candidate HEAD**:

- [ ] `docs/BROWSER_FEATURE_SCENARIO_RECONCILIATION.md` is executed by ChatGPT Chat and reaches its final PASS after any bounded remediation/re-audit loop.
- [ ] `docs/FULL_USER_E2E_SCENARIOS.md` is executed by ChatGPT Chat and reaches its final PASS after any bounded remediation/re-run loop.
- [ ] Neither exhaustive user test contains required FAIL, PARTIAL, or BLOCKED scenarios.
- [ ] Actual delivery and failure/recovery evidence are retained.
- [ ] Destructive lifecycle and zero-orphan cleanup gates are PASS.
- [ ] Unresolved P0 / P1 / user-blocking P2 findings are zero.
- [ ] The final Browser and Full User E2E PASSes are on the same HEAD; only then is that HEAD frozen as the release candidate.
- [ ] Exact-head machine qualification is PASS on the frozen candidate.
- [ ] Evidence roots and Work Packet/run IDs for both exhaustive tests are recorded in the release decision.

Mandatory order after feature-roadmap implementation closure:

~~~text
Browser Feature Scenario Reconciliation PASS1
→ batch remediation
→ Browser Feature Scenario Reconciliation PASS2
→ Full User E2E PASS1
→ batch remediation
→ re-establish Browser Feature Scenario Reconciliation on the remediated HEAD
→ Full User E2E PASS2
→ candidate freeze
→ exact-head machine qualification
→ release-specific gates
→ final exact-head CI
→ release audit
→ owner/manual acceptance
→ release authorization/publication
~~~

Machine Full Regression/operational E2E passes do not substitute for either exhaustive ChatGPT-executed user test. CI/static contract validation only proves the gates are configured; it does not count as execution PASS. Actual PASS evidence must be retained in the active release Work Packet for the exact candidate.

Any relevant product change after either final user-test PASS invalidates affected evidence and returns execution to the appropriate user-test loop before a new candidate freeze. If machine qualification finds a defect requiring product changes, unfreeze the candidate and re-establish affected Browser/Full User E2E evidence before qualifying a new candidate.

---

## Sign-off

| Role | Name | Date |
|------|------|------|
| Platform operator | | |
| Security review | | |
