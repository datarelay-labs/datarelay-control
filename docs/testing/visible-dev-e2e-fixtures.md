# Visible dev E2E UI fixtures

This workflow seeds **idempotent**, **UI-visible** catalog rows (names prefixed with
`[DEV E2E] `) so you can open the product UI and run **Run Once** for each supported
source type against **local lab services only** (no public internet).

## Seeding

When `ENABLE_DEV_VALIDATION_LAB=true` and `APP_ENV` is not production, the API runs the idempotent seed on startup (see `run_visible_e2e_fixtures_startup` in `app/dev_validation_lab/runtime.py`). Set `SKIP_VISIBLE_E2E_SEED=1` to disable. Re-running does not create duplicate connectors/streams/destinations/routes with the same names (upsert by name in `app/dev_validation_lab/visible_e2e_seed.py`). The seed can also be run on its own (below).

### Where entities appear in the UI

| Area | What to look for |
|------|------------------|
| **Connectors** | `[DEV E2E] HTTP API Connector`, `[DEV E2E] S3 Object Connector`, `[DEV E2E] Database Query Connector`, `[DEV E2E] Remote File Connector` |
| **Streams** | `[DEV E2E] HTTP API Stream`, `[DEV E2E] S3 Object Stream`, `[DEV E2E] Database Query Stream`, `[DEV E2E] Remote File Stream`, `[DEV E2E] Webhook Receiver Stream` |
| **Destinations** | `[DEV E2E] Webhook Destination`, `[DEV E2E] Syslog UDP Destination`, `[DEV E2E] Syslog TCP Destination`, `[DEV E2E] Syslog TLS Destination` |
| **Routes** | Open each stream’s routing: webhook route on all four streams; UDP/TCP/TLS syslog routes on the **HTTP** stream |

Each stream has **mapping**, **enrichment**, and a **checkpoint** row created by the same seed (no StreamRunner semantic changes).

### Manual Run Once

1. Open **Streams** and select a `[DEV E2E] …` stream.
2. Use **Run Once** from the runtime UI (same as continuous validation readiness).

The S3, database query and remote file sources need their local fixtures (MinIO, fixture PostgreSQL, SFTP) running on loopback; `scripts/test/native-source-fixtures.sh` shows the fixture identities and ports the seed expects.

## Seed UI-visible fixtures alone

Set `DATABASE_URL` to an allow-listed local development catalog (loopback, user `gdc`; see `specs/037-visible-dev-e2e-fixtures/spec.md`).

Run (idempotent — safe to run twice):

```bash
PYTHONPATH=. python3 -m app.dev_validation_lab.visible_e2e_seed
```

### Local disposable catalog named `gdc`

When you intentionally use a **local** PostgreSQL database named `gdc` on
loopback outside the canonical lab ports, opt in explicitly:

```bash
DATABASE_URL=postgresql://gdc:gdc@127.0.0.1:5432/gdc \
  PYTHONPATH=. python3 -m app.dev_validation_lab.visible_e2e_seed --local-dev-mode
```

The seed **refuses** cloud-looking hosts and `APP_ENV=production` / `prod`.

### Environment overrides

| Variable | Purpose | Default |
|----------|---------|---------|
| `DATABASE_URL` | Platform catalog (PostgreSQL) | required; set it explicitly |
| `WIREMOCK_BASE_URL` | HTTP source base URL | `http://127.0.0.1:28080` |
| `GDC_VISIBLE_E2E_WEBHOOK_BASE_URL` | Webhook destination base | `http://127.0.0.1:18091` |
| `GDC_VISIBLE_E2E_SYSLOG_HOST` | Syslog destinations host | `127.0.0.1` |
| `GDC_VISIBLE_E2E_SYSLOG_PLAIN_PORT` | UDP + TCP (plaintext) | `15514` |
| `GDC_VISIBLE_E2E_SYSLOG_TLS_PORT` | TLS listener (host map) | `16514` |
| `SOURCE_E2E_MINIO_*` | MinIO S3-compatible source | see `scripts/test/native-source-fixtures.sh` |
| `SOURCE_E2E_SFTP_*` | SFTP remote file source | see same |
| `SOURCE_E2E_PG_FIXTURE_*` | Fixture DB for `DATABASE_QUERY` | see same |

## Remote File live EPS ceiling (M1-06)

The visible [DEV E2E] Remote File Stream reads one bounded 40-event NDJSON
fixture by exact filename. A one-second polling interval permitted 31+ actual
completed polls per minute, exceeding 20 ingested EPS even though the
configuration's generic estimate was inside the 5-20 band. The isolated
validation fixture therefore uses a **two-second minimum polling interval**.
All other validation sources keep their existing cadence.

After the changed implementation is installed on the isolated preview, update
only the exact owned [DEV E2E] Remote File Stream configuration through the
guarded development fixture path. Verify two consecutive 60-second windows
using run_complete.input_events; compare each enabled Route's receipts by
run ID, and preserve operator-created objects and credentials. This native
test does not substitute for authenticated Browser acceptance.

## Feeder endpoint readiness (M1-07)

The development feeder sends synthetic Webhook Receiver events to
LAB_THROUGHPUT_API_BASE_URL. Before starting or restarting, identify the
currently served development API and verify /health on that exact address.
A previous preview port can disappear without warning. The collector being
healthy does not prove the inbound Webhook source is receiving fresh events.

Start the feeder using the existing development/fixture environment:

    LAB_THROUGHPUT_API_BASE_URL=http://CURRENT_DEV_API_HOST:CURRENT_API_PORT \
      ./scripts/dev-validation/start-lab-throughput-feeder.sh --tick-seconds 1

The launcher rejects an unreachable API before it generates fixture traffic.
Before restarting an already-running feeder, verify its owned process PID,
worktree, APP_ENV=development and isolated preview catalog; stop only that
feeder, not the scheduler or API. Never put credentials in durable evidence
files or alter unrelated operator resources. Afterwards, verify a test-only
Webhook POST and two non-overlapping 60-second windows of real
run_complete.input_events and per-Route delivery receipts. Count ingested
events once per Stream, not once per Route. Keep final authenticated Browser
acceptance separate from these native runtime checks.

## Syslog TLS destination

The `[DEV E2E] Syslog TLS Destination` targets a local TLS syslog listener on port **16514** (plaintext TCP/UDP on **15514**) and uses `tls_verify_mode=insecure_skip_verify` for lab convenience only.

## Cleaning `[DEV E2E]` fixtures

There is **no automatic cleanup** in the seed (by design: no accidental removal
of unrelated rows).

If a future **safe cleanup mode** is added, it should:

1. Restrict itself to streams/connectors/destinations whose `name` starts with `[DEV E2E] `.
2. Delete **routes** only for those lab streams (and optionally only toward lab destinations).
3. Remove dependent **mappings**, **enrichments**, and **checkpoints** for those streams.
4. Delete **streams**, then **sources** / **connectors**, then **destinations**, respecting
   foreign keys and any delivery log retention policies.

Until then, use a disposable catalog (`gdc` or `gdc_e2e_test`) or manual SQL in a **test-only** environment.

## Safety guardrails (summary)

- **PostgreSQL only** for the platform catalog; no SQLite fallback in this workflow.
- **Loopback + allow-listed DB:** `gdc` on local dev/platform ports, user `gdc`; the seed module also allows `gdc_e2e_test`.
- **No production reset:** `reset-db.sh` wraps `reset-dev-validation-db.sh`, which refuses anything other than the local `gdc` dev-validation database.
- **No deletes of non-lab rows** in the visible seed: only creates/updates rows whose names are under `[DEV E2E] ` (and routes tied to those streams/destinations).
- **No external internet:** URLs must resolve to loopback for WireMock, webhook, MinIO, syslog, fixture DB, SFTP.
- **No real credentials:** lab defaults only (see the seed module).
- **StreamRunner / checkpoint semantics** unchanged (seed uses the same checkpoint-after-delivery model as production; see `specs/002-runtime-pipeline/spec.md`).

## Verification commands

```bash
bash -n scripts/validation-lab/reset-db.sh
```


## Isolated HTTPS development preview (UX M1-01 / M1-02)

The native seeder can target an existing isolated preview catalog without changing
its administrator, authentication configuration or operator-owned resources.
Before seeding, verify the actual HTTPS UI/API source identity, reverse-proxy
upstreams, loopback PostgreSQL binding and schema. Retain a private catalog backup,
proxy configuration snapshot, administrator preservation digest and existing object
IDs. A login-page HTTP 200 is not authenticated browser acceptance.

The preview opt-in requires all of the following: `APP_ENV=development`,
`--local-dev-mode`, a loopback PostgreSQL host, port `55441`, user `gdc`, and
`--preview-database` exactly matching a catalog named
`datarelay_rue2e_preview_<8-to-32 lowercase hex characters>`. URI options,
fragments, additional path segments, service-name host aliases and any other database
name are refused. Missing opt-in keeps the
existing allowlist unchanged. No production environment is accepted.

```bash
# DATABASE_URL must already identify the verified isolated preview, not gdc_pytest.
# Preserve the existing process authentication/encryption environment.
APP_ENV=development PYTHONPATH=. python3 -m app.dev_validation_lab.visible_e2e_seed \
  --local-dev-mode --preview-database "$VERIFIED_PREVIEW_DATABASE"
```

Run the same native command twice and compare Connector/Source/Stream/Route/
Destination/Mapping/Enrichment/Checkpoint IDs and counts. Both runs must keep the
same IDs and retain the administrator preservation digest. Resources are labelled
`[DEV E2E]`; the seed does not reset the catalog or delete operator rows.

Affected verification is `DEV-VALIDATION-EPS-GUARDRAIL` in
`.engineering/tests.yaml`. Run its pytest command on the dedicated `gdc_pytest`
catalog, never on the preview catalog. Configured EPS tests do not prove live
5–20 EPS: UX M1-06 separately requires two consecutive 60-second measurement
windows with per-Stream input and per-Route receiver reconciliation. Seeding does
not establish authenticated Browser or independent two-user acceptance.
