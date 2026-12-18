# Data Relay Documentation

**Product:** Data Relay — Enterprise Data Control Gateway (OSS v1.0 GA)
**Hub role:** Central index for operator, architect, and release documentation.

---

## Start here

| Document | Audience | Description |
|----------|----------|-------------|
| [Source-of-Truth Authority Map](./architecture/source-of-truth-index.md) | Contributors / AI agents | **Read first for product/spec authority and conflict resolution** |
| [Source-of-Truth Directory Manifest](./source-of-truth/README.md) | Contributors / product | Current designated product/UX documents and known metadata mismatches |
| [Getting Started](./getting-started/GETTING-STARTED.md) | New operators | First connector → stream → deploy → monitoring walkthrough |
| [Architecture Overview (OSS v1)](./architecture/OSS-v1-ARCHITECTURE.md) | Integrators, architects | Current mental model and runtime overview; derived from normative sources/specs |
| [Root README](../README.md) | Everyone | Install, quick start, project overview |

---

## Release & GA

| Document | Description |
|----------|-------------|
| [OSS v1.0 GA Release Notes](./release/OSS-v1.0-GA-RELEASE-NOTES.md) | GA feature summary, milestones, known gaps, upgrade |
| [OSS v1 RC Release Notes](./release/OSS-v1-RC-RELEASE-NOTES.md) | Prior RC release notes |
| [Known Limitations](./release/KNOWN-LIMITATIONS.md) | Route bundle persist, scale, experimental flags |
| [OSS v1.0 GA Checklist](./release/OSS-v1.0-GA-CHECKLIST.md) | Pre-release verification checklist |
| [Production Checklist](./release/production-checklist.md) | Go-live security and operations |
| [Installation Validation](./release/installation-validation.md) | Post-install verification steps |
| [Release Readiness Audit](./release/release-readiness-audit.md) | M20.4 OSS surface audit |
| [CHANGELOG](../CHANGELOG.md) | Version history |

---

## Architecture & Design

| Document | Description |
|----------|-------------|
| [Route Processing Persist Roadmap](./architecture/route-processing-persist-roadmap.md) | v1.x route bundle persist backlog |
| [Rust Data Plane](./architecture/rust-data-plane.md) | Python control plane / Rust runtime data plane split, boundary and security properties |
| [Native Linux Install](./architecture/native-linux-install.md) | Native-only design; internal lifecycle implemented, actual host qualification pending |
| [Route Processing UX Spec](./ux/DATA-RELAY-ROUTE-PROCESSING-UX-SPEC.md) | Inherit/override UX contract |
| [Runtime Capability Matrix](./runtime/runtime-capability-matrix.md) | Feature availability matrix |
| [Schema Drift Runtime Spec](./ux/DATA-RELAY-SCHEMA-DRIFT-POLICY-RUNTIME-SPEC.md) | Schema drift policy behavior |

---

## UX & Operations

| Document | Description |
|----------|-------------|
| [Dashboard Operational Monitoring](./ux/dashboard-operational-monitoring.md) | Dashboard charter implementation |
| [Operator Runbook](./operator-runbook.md) | Day-2 operator procedures |
| [Product Charter (source)](./source-of-truth/PRODUCT-CHARTER-Version-1.2.1-FINAL.txt) | Top-level product authority |
| [UX Charter (source)](./source-of-truth/DATA-RELAY-UX-CHARTER-v1.2.1-FINAL.txt) | UX design authority |
| [Stream Wizard UX Charter (source)](./source-of-truth/DATA-RELAY-STREAM-WIZARD-UX-CHARTER-v5.2-FINAL.txt) | Wizard step authority |

---

## Governance

| Document | Description |
|----------|-------------|
| [Governance UX Charter (source)](./source-of-truth/GOVERNANCE-UX-CHARTER-v1.1-FINAL.txt) | Governance surface design |
| [Governance Workspace UX Charter (source)](./source-of-truth/DATA-RELAY-GOVERNANCE-WORKSPACE-UX-CHARTER-v1.1-FINAL.txt) | Workspace MVP spec |
| [Support Bundle](./admin/support-bundle.md) | Diagnostic export procedure |
| [Backup & Restore](./admin/backup-restore.md) | Configuration backup |

---

## Route Processing

| Document | Description |
|----------|-------------|
| [Route Processing UX Spec](./ux/DATA-RELAY-ROUTE-PROCESSING-UX-SPEC.md) | Full UX spec (wizard, route edit, effective status) |
| [Route Persist Roadmap](./architecture/route-processing-persist-roadmap.md) | Known persist gaps and v1.x MVP scope |
| Specs 091–097 | `../specs/091-route-processing-architecture/` through `097-route-processing-ux/` |

---

## Performance

| Document | Description |
|----------|-------------|
| [Performance P0 Report](./performance/performance-p0-optimization-report.md) | Runtime loading and catalog caches |
| [Performance P1 Report](./performance/performance-p1-optimization-report.md) | Streams N+1, lazy routes, recharts chunk |

---

## Deployment

| Document | Description |
|----------|-------------|
| [Native Linux Install (design)](./architecture/native-linux-install.md) | Active native-only deployment roadmap |
| [Native Install Guide](./deployment/native-install-guide.md) | Candidate admission and read-only status |
| [Native Upgrade / Rollback](./deployment/native-upgrade-rollback.md) | Lifecycle planning, recovery and removal |
| [Native Backup / Restore](./deployment/native-backup-restore.md) | Preservation and recovery requirements |
| [Native Offline Install](./deployment/native-offline-install.md) | Signed bundle verification and isolated admission |
| [Native HTTPS / nginx](./deployment/native-nginx.md) | Installed HTTPS observation and operator boundary |

Existing historical deployment references (not active native roadmap):

| Document | Description |
|----------|-------------|
| [Install Guide](./deployment/install-guide.md) | Detailed installation |
| [Upgrade Guide](./deployment/upgrade-guide.md) | Version upgrade procedure |
| [HTTPS Reverse Proxy](./deployment/https-reverse-proxy.md) | TLS termination |
| [Backup & Restore (deployment)](./deployment/backup-restore.md) | Deployment-level backup |
| [Docker Platform](./docker-platform.md) | Compose topology |

---

## Testing & Development

| Document | Description |
|----------|-------------|
| [Backend Full Test](./testing/backend-full-test.md) | Backend test suite guide |
| [Dev Validation Lab](./testing/dev-validation-lab.md) | Internal lab (non-OSS) |
| [E2E Regression](./testing/e2e-regression.md) | End-to-end test matrix |
| [Building the Rust Data Plane](./development/native-dataplane-build.md) | Rust toolchain, wheel build, native CI gates |

---

## Specifications (Spec Kit)

Numbered specs live under [`../specs/`](../specs/). Key entries:

| Spec | Topic |
|------|-------|
| 001 | Core architecture |
| 002 | Runtime pipeline |
| 004 | Delivery routing |
| 065 | Protection engine |
| 067 | Failover routing |
| 068 | Replay engine |
| 069 | Quarantine MVP |
| 091–096 | Route processing architecture |
| 097 | Route processing UX |

Authority map: [`architecture/source-of-truth-index.md`](./architecture/source-of-truth-index.md)
Specification constitution: [`.specify/memory/constitution.md`](../.specify/memory/constitution.md)
Complete spec navigation: [`.specify/specs-index.md`](../.specify/specs-index.md)

---

## Historical / superseded documentation

Historical audits, pre-charter design documents, old release snapshots, and retired workflow material remain available for traceability but do not define current behavior. Start at [`architecture/source-of-truth-index.md`](./architecture/source-of-truth-index.md) before using any historical document as implementation context.

- [`archive/`](./archive/) — archived design/audit material
- [`master-design.md`](./master-design.md) — SUPERSEDED pre-charter master design retained for old section links


---

## Samples

Example JSON configurations: [`../samples/`](../samples/)

---

*Data Relay documentation index. Authority structure reviewed: 2026-09-20.*


---

<!-- DATA RELAY CONTROL NATIVE MCP — OWNER DIRECTION 2026-12-12 -->

## Planned product workstream

[Native MCP Product & Architecture Charter](architecture/DATA-RELAY-CONTROL-NATIVE-MCP-CHARTER.md) — AI-assisted configuration and operations, MCP-01–10, competitor evidence and client acceptance. Owner-approved direction, not implemented or released.
