# Getting Started with Data Relay OSS v1.0

**Audience:** First-time operators setting up their first data pipeline  
**Prerequisite:** Data Relay installed and reachable ([Quick Start](../../README.md#quick-start))  
**Time:** ~30–45 minutes for a simple HTTP → Webhook pipeline

---

## Overview

Data Relay connects **sources** to **destinations** through **streams** and **routes**. The recommended first-time path:

```
Connector  →  Stream Wizard  →  Deploy  →  Monitoring
```

> **Note:** Select an existing Connector or create one from the Connect step using **Add Connector to this Data Flow**. You can also create Connectors separately before opening the Stream Wizard.

---

## Step 1 — Create a Connector

A **Connector** defines how Data Relay reaches your source product (credentials, base URL, product group).

### Actions

1. Open **Connectors** in the sidebar.
2. Click **New Connector** (or navigate to `/connectors/new`).
3. Choose a source type (e.g. **HTTP API Polling**).
4. Enter connection details:
   - Name (e.g. `My API Connector`)
   - Product group (used for Stream Group display on Dashboard/Streams)
   - Base URL, authentication, timeout
5. Save the connector.

### Sample configuration

See [`samples/http/example-api.json`](../../samples/http/example-api.json) for a reference payload.

**Screen to open:** Connectors overview → New Connector form.

### Tips

- Product group names appear as **Stream Groups** on the Dashboard and Streams console.
- Store credentials in the platform. The console and API never show a saved secret again (it reads as `********`). Secrets are stored in the product PostgreSQL database without application-level encryption, so restrict database access and protect database backups.

---

## Step 2 — Create a Stream (Wizard: Connect)

1. Open **Streams** → **New Stream** (`/streams/new`).
2. **Connect** step:
   - Select the Connector created in Step 1, or add a Connector directly within the Data Flow.
   - Configure the HTTP source: method, endpoint path, polling interval.
   - Complete authentication if required.

**Screen to open:** Stream Wizard — Connect step with connector selected.

### Tips

- You can advance to the next step only after basic connection fields are filled.
- If no Connector exists, create one within the Connect step and return to the Data Flow.

---

## Step 3 — Sample Test (Wizard: Sample & Record Selection)

Validate that Data Relay can reach your source and identify event records.

### Actions

1. **Run Test** — execute a sample API call against the source.
2. Confirm a successful response.
3. Set **Record path** / **Event root** so the platform knows where events live in the payload.
4. Confirm **Checkpoint** preview (where ingestion will resume).

**Screen to open:** Sample step — successful API test + record path.

### Tips

- This step has the strictest gates — complete API test and record selection before advancing.
- Use the response preview to pick JSONPath for record selection.

---

## Step 4 — Destination (Wizard: Destinations)

Choose where events will be delivered. Each destination becomes a **route** on the stream.

### Actions

1. Select one or more **Destinations**. Use **Create destination here** to create one without leaving the wizard, or create it under **Delivery → Destinations**. Select the new Destination explicitly to attach it to the Stream.
2. Configure per-route delivery settings (enabled, failure policy, formatter).
3. Review route drafts in the list.

**Screen to open:** Destinations step — destination selected, route draft visible.

### Sample destinations

- Webhook: [`samples/destinations/`](../../samples/destinations/)
- Syslog: see deployment docs

### Tips

- **Destination-first** is intentional: pick targets before configuring transform/protection.
- Reusable destinations can serve multiple streams.

---

## Step 5 — Transform & Route Processing (Wizard: Route Processing)

Configure **Shared Processing** (applies to all routes unless overridden) and optional per-route overrides.

### Actions

1. **Shared Transform** — map source fields to a canonical shape (JSONPath / JSONata).
2. **Shared Enrichment** (optional) — add derived fields.
3. **Data Protection** (optional) — protection, classification, policy intents.
4. Per-route cards — set **Inherit Global** or **Override** per concern (Transform, Protection, Classification, Policy).

> **Persistence:** Complete route Transform, Protection, Classification, and Policy override bundles persist at deploy and are checked against their effective configuration. Empty overrides marked **Intent only** are not persisted. Treat a reported effective-configuration mismatch as a blocked deployment until corrected. See [Known Limitations](../release/KNOWN-LIMITATIONS.md#route-bundle-persist).

**Screen to open:** Route Processing — shared mapping + route list.

### Sample mapping

[`samples/mappings/example-mapping.json`](../../samples/mappings/example-mapping.json)

---

## Step 6 — Deploy (Wizard: Deploy)

Review the **Deployment Decision Center** and create the stream.

### Actions

1. Review deploy summary — routes, processing status projections, readiness checks.
2. Click **Create Stream** (and optionally **Start**).
3. Note any warnings (e.g. Intent only overrides).

**Screen to open:** Deploy step — readiness green, create button.

### After deploy

- Stream appears on **Streams** console under its product group.
- Routes are listed under **Delivery → Data Flows**.

---

## Step 7 — Monitoring

Confirm the pipeline is healthy and events are flowing.

### Dashboard (daily check)

1. Open **Dashboard** (`/monitoring`) — default landing page.
2. Review **Overall Health**, **Group KPI**, **Operational Issues**.
3. Drill down: click a group → **Streams** opens with `expand_group` query.

**Screen to open:** Dashboard — health hero + group KPI strip.

### Streams console

1. Open **Streams** — streams grouped by product.
2. Expand a group to see per-stream status, rates, issues.
3. Click a stream row → **Stream Runtime** detail.

**Screen to open:** Streams — expanded group with RUNNING status.

### Stream runtime

- Start / Stop / Run Once controls
- Metrics, health, routes, delivery logs, checkpoint
- Webhook receivers: posts that arrive together are processed one after another. A post that cannot get its turn
  within 20 seconds is answered with HTTP 503 and `Retry-After`; its events were not taken, so the sender has to
  send it again. The Stream page counts these posts as **Refused while busy**
- Backfill (not for webhook receivers; an HTTP request needs a time placeholder such as `{{start_ts}}`)

**Screen to open:** Stream runtime — overview tab with metrics.

---

## Optional — Governance

If your role includes `governance_read`:

| Surface | When to use |
|---------|-------------|
| **Governance → Violations** | Policy violations triage |
| **Governance → Quarantine** | Held events review and release |
| **Governance → Replay** | Re-deliver recorded events |
| **Governance → Notifications** | Email/webhook alert channels |

Governance is **optional** — core delivery works without configuring governance rules.

---

## Optional — Multi-factor authentication

Each local user can turn on an authenticator app under **Administration → Admin settings → Authenticator (TOTP) MFA**.
The server first needs its own encryption key for the authenticator secrets. A native install does not create one, so
until then the page answers "MFA encryption is not configured". On the server, as root:

1. Generate a key with `openssl rand -hex 32` and keep a copy in your secret manager. Accounts with MFA cannot sign
   in without this key, so losing it means an Administrator has to reset MFA for each of them.
2. Add the line `GDC_MFA_ENCRYPTION_KEY_HEX=<the 64 hex characters>` to
   `/etc/datarelay-control/datarelay-control.env`. Keep the file's owner and permissions.
3. Restart the API: `systemctl restart datarelay-control-api`.

---

## Delete and retention lifecycle

Deleting active configuration is irreversible in the product UI. Review the impact dialog and use the required confirmation; cancel if the impact is not what you intend.

| Entity | Before deleting | Effect |
|---|---|---|
| Connector | Delete dependent Streams first. Disabling a Stream alone does not remove the dependency. Type the exact saved Connector name. | Removes the connector and its source configuration. |
| Stream | Stop the Stream and wait for runtime ownership to be released. Type its exact name. | Deletes its Routes, checkpoint, protection configuration, delivery logs, quarantine records (including decisions), replay jobs and backfill jobs. Connector, source and destination records remain. |
| Destination | Disable it and remove or reassign every Route, failover and dynamic Route binding. Type its exact name. | Delivery logs remain with the Destination association removed; replay jobs targeting this Destination are deleted. |
| Route / Data Flow | Disable before deleting directly, or review the Remove Route impact in Stream Edit and save the change. | Removes its delivery path and transform/policy configuration; delivery logs, quarantine events and replay jobs retain their records but lose the Route association. Route analytics are removed. |

Configuration revisions and audit records may remain under their retention rules even when the active configuration has been removed. A retained revision is not a promise that a deleted object can be restored. Export configuration before removal if you need to recreate it; exports do not preserve credentials. A log link scoped to a deleted Route may no longer match detached history: explicitly remove that Route filter to inspect wider Stream history.

---

## Troubleshooting quick reference

| Symptom | First check |
|---------|-------------|
| No data on Dashboard | Stream status STOPPED? Source reachable? |
| Deploy blocked | Sample test incomplete? Destination missing? |
| Route override not applied after deploy | Intent only? → Route Edit to persist bundle |
| Slow Streams page (50+ streams) | Expected — see [Known Limitations](../release/KNOWN-LIMITATIONS.md#streams-scale-50) |

---

## Next steps

| Document | Purpose |
|----------|---------|
| [Architecture Overview](../architecture/OSS-v1-ARCHITECTURE.md) | Mental model deep dive |
| [Operator Runbook](../operator-runbook.md) | Day-2 operations |
| [Production Checklist](../release/production-checklist.md) | Go-live checklist |
| [Known Limitations](../release/KNOWN-LIMITATIONS.md) | Full gap reference |

---

*Data Relay OSS v1.0 — Getting Started guide.*


---

<!-- DATA RELAY CONTROL NATIVE MCP — OWNER DIRECTION 2026-12-12 -->

## Planned AI-driven onboarding

Native MCP is on the product roadmap. When qualified, external MCP clients will configure and test existing flows on behalf of authorized users. Until then use the documented supported onboarding workflow. No MCP connection endpoint is advertised here. [Target design](../architecture/DATA-RELAY-CONTROL-NATIVE-MCP-CHARTER.md).
