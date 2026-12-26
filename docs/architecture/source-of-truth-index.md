# Data Relay Control Authority Map

**Role:** Canonical registry of repository authority; this file is not itself a replacement Product Charter.
**Last reviewed:** 2026-10-09
**Canonical product-document directory:** `docs/source-of-truth/`

## Current Data Relay Control product scope

Data Relay Control v1 current product scope includes:

- Phase A — Foundation
- Phase B — Data Control Runtime
- Phase C — Governance
- Phase D — OSS Release / closure
- approved Control-v1 core closure work recorded by the canonical roadmap

**Removed from Data Relay Control scope:** Phase E (AI Gateway). Existing AI code/specs may remain in-repo as separate-domain or historical material, but they are not Control product authority, completion work, release readiness, final E2E requirements, or delivery backlog.

**Outside Data Relay Control v1:** Phase F (Enterprise Edition).

**Post-v1 deferred:** Phase G / M29 Connector Marketplace & Ecosystem. Existing Marketplace foundations may remain when runtime-safe, but M29 does not contribute to Control v1 completion percentage or block release. Further Marketplace work requires an explicitly approved future final specification.

## Authority model

Data Relay Control separates **intended behavior** from **observed implementation state**.

### Intended product behavior

1. **Product Charter** — top-level product identity, scope, non-goals, architecture principles.
2. **Current subordinate Source-of-Truth documents** listed below — WBS, UX, governance, and domain product contracts.
3. **Current task-relevant implementation specification** under `specs/` — bounded engineering contract translating product intent into implementation requirements.
4. **ADR / runbook** — authority only for the durable architecture decision or operational procedure it explicitly owns.

### Observed system state

Actual code, schemas, configuration, runtime state, migrations, and deterministic tests are authoritative evidence of what the system does now. They do not override an explicit current product requirement merely because implementation has drifted.

### Engineering process

`AGENTS.md` and `.engineering/*` define engineering workflow, validation selection, and release evidence. They are not product-feature specifications.

### Derived / historical knowledge

`README.md`, architecture overviews, release notes, audit reports, Wiki/Athena, and archived documents explain or record state. They must not create a competing product contract.

## Current product / UX documents

| Priority | Role | Current designated document | Notes |
|---:|---|---|---|
| 1 | Product Charter | [`PRODUCT-CHARTER-Version-1.2.1-FINAL.txt`](../source-of-truth/PRODUCT-CHARTER-Version-1.2.1-FINAL.txt) | Top-level product authority |
| 2 | Master WBS | [`MASTER-WBS-Version-1.2.1-FINAL.txt`](../source-of-truth/MASTER-WBS-Version-1.2.1-FINAL.txt) | Planning/milestone authority; subordinate to Product Charter |
| 3 | UX Charter | [`DATA-RELAY-UX-CHARTER-v1.2.1-FINAL.txt`](../source-of-truth/DATA-RELAY-UX-CHARTER-v1.2.1-FINAL.txt) | Product UX authority |
| 3 | Stream Wizard UX Charter | [`DATA-RELAY-STREAM-WIZARD-UX-CHARTER-v5.2-FINAL.txt`](../source-of-truth/DATA-RELAY-STREAM-WIZARD-UX-CHARTER-v5.2-FINAL.txt) | Stream Wizard authority |
| 3 | Governance UX Charter | [`GOVERNANCE-UX-CHARTER-v1.1-FINAL.txt`](../source-of-truth/GOVERNANCE-UX-CHARTER-v1.1-FINAL.txt) | Governance surface UX |
| 3 | Governance Workspace UX Charter | [`DATA-RELAY-GOVERNANCE-WORKSPACE-UX-CHARTER-v1.1-FINAL.txt`](../source-of-truth/DATA-RELAY-GOVERNANCE-WORKSPACE-UX-CHARTER-v1.1-FINAL.txt) | Governance workspace UX |
| 3 | Governance Workspace Spec | [`DATA-RELAY-GOVERNANCE-WORKSPACE-v1.1-FINAL.txt`](../source-of-truth/DATA-RELAY-GOVERNANCE-WORKSPACE-v1.1-FINAL.txt) | Governance workspace product contract |
| 3 | Governance & Transform Policy | [`DATA-RELAY-GOVERNANCE-AND-TRANSFORM-POLICY-DRAFT-v1.1-FINAL.txt`](../source-of-truth/DATA-RELAY-GOVERNANCE-AND-TRANSFORM-POLICY-DRAFT-v1.1-FINAL.txt) | Designated current file; internal header still says Draft |
| 3 | Union Schema UX Spec | [`DATA-RELAY-UNION-SCHEMA-UX-SPEC-v1.1-FINAL.txt`](../source-of-truth/DATA-RELAY-UNION-SCHEMA-UX-SPEC-v1.1-FINAL.txt) | Union Schema UX/product contract |

Version/header inconsistencies are documented in [`docs/source-of-truth/README.md`](../source-of-truth/README.md). Do not infer or silently normalize those source-document versions.

## Implementation specification system

- Current implementation specifications live under [`specs/`](../../specs/).
- [`.specify/specs-index.md`](../../.specify/specs-index.md) is a complete navigation index generated from the tracked spec set.
- [`.specify/memory/constitution.md`](../../.specify/memory/constitution.md) is a small implementation-governance bridge and must remain subordinate to this authority model.
- A specific current spec owns its bounded implementation contract only when it does not conflict with higher product/UX authority.
- If a current spec conflicts with a higher current product document, stop and resolve the conflict explicitly rather than choosing whichever is newer or easier to implement.
- Phase E AI Gateway specs (`070-ai-gateway-mvp`, `081-ai-policy-enforcement`, `082-ai-audit-inspection`, `090-m31-2-ai-stream-ux`) remain tracked for navigation but are **Outside Data Relay Control** — separate-domain / historical reference only. They are not current Control implementation authority and must not drive Control delivery, completion accounting, release readiness, or final E2E requirements.

## Current architecture entry points

| Purpose | Document | Authority role |
|---|---|---|
| Current architecture overview | [`OSS-v1-ARCHITECTURE.md`](OSS-v1-ARCHITECTURE.md) | Derived current architecture explanation; links to normative sources/specs |
| Core architecture contract | [`specs/001-core-architecture/spec.md`](../../specs/001-core-architecture/spec.md) | Implementation contract |
| Runtime pipeline contract | [`specs/002-runtime-pipeline/spec.md`](../../specs/002-runtime-pipeline/spec.md) | Implementation contract |
| Delivery / routing contract | [`specs/004-delivery-routing/spec.md`](../../specs/004-delivery-routing/spec.md) | Implementation contract |
| Route Processing architecture | [`specs/091-route-processing-architecture/spec.md`](../../specs/091-route-processing-architecture/spec.md) | Normative authority is only the Current contract section. Sections 1 through the appendices are historical M13.1 foundation design and non-normative, including staged implementation, future, no-op, and pre-split statements |
| Route Processing UX | [`specs/097-route-processing-ux/spec.md`](../../specs/097-route-processing-ux/spec.md) | Current Route Processing UX contract |
| Rust data plane | [`rust-data-plane.md`](rust-data-plane.md) | Derived explanation of the Python control plane / Rust data plane split; authority is the Master WBS C-PERF amendment (2026-11-27) |
| Native Linux install | [`native-linux-install.md`](native-linux-install.md) | Derived design and implementation plan for the native, systemd-managed install; authority is the Master WBS C-NATIVE amendment (2026-12-12) |

Route Processing is the only supported product runtime. An explicit `GDC_ROUTE_PROCESSING_ENABLED=false` is rejected; rollback uses a previous release image rather than a parallel in-process runtime.

## Conflict-resolution rule

1. Confirm that both artifacts are current, not archived/superseded.
2. Apply the authority layers above; a lower layer cannot expand or contradict a higher layer.
3. Treat code/runtime divergence as implementation drift, not an automatic requirement rewrite.
4. If two artifacts at the same authority layer conflict, fail closed and create an explicit product/specification decision.
5. Do not resolve conflicts from filename version, commit date, or AI inference alone.

### Owner-approved Flow-First information architecture (#354/#413, 2026-10-09)

The owner explicitly approved a **Data Flows operational topology** (existing Routes overview, **no new backend DataFlow model**) as the primary place to understand actual Stream -> per-Route Processing -> Destination edges and their runtime-backed metrics. Streams retain source/collection/execution ownership. Reusable Connectors and Destinations are grouped under Connections; the global CTA becomes **New Data Flow**, which reuses the canonical five-stage Stream Wizard and lets an authorized operator create missing Connector/Destination prerequisites **without losing the draft**. Existing Route Edit, Stream, Connector, Destination and Governance deep links remain compatible. Origin/receiver evidence and unknown metrics must not be invented.

The current designated **UX Charter §4/§5/§21/§26/§29/§31** and **Stream Wizard UX Charter owner addendum** implement this expressly approved design, while **Master WBS owner-approved UX convergence** records the still-pending implementation work. The Product Charter scope is unchanged: no alternate runtime, database entity, Marketplace M29, AI Gateway or Enterprise feature. Historical pre-approval navigation recommendations are superseded only within this bounded UX decision. Governance navigation remains governed by separate #362 exception below.

Detailed source-to-code implementation contract: [`docs/ux/DATA-RELAY-FLOW-FIRST-IA-IMPLEMENTATION-CONTRACT.md`](../ux/DATA-RELAY-FLOW-FIRST-IA-IMPLEMENTATION-CONTRACT.md), subordinate to current source-of-truth documents. Execution remains in existing [roadmap #354](https://github.com/datarelay-labs/datarelay-control/issues/354) / [packet #413](https://github.com/datarelay-labs/datarelay-control/issues/413) / Draft PR #414; no new competing roadmap. Document approval does **not** equal source implementation, authenticated browser PASS, two-user E2E PASS, merge or release authorization.

### Owner-approved exclusive integrated UX program (#354/#413, 2026-10-14)

The owner has now explicitly approved adding **all previously researched UI outcomes and promised implementation** to the product roadmap with exclusive priority until completion. Current UX/Wizard charter and Master WBS owner addenda authorize the same-workspace configure/preview/operate design and the [complete 61-task WBS](../ux/CONTROL-UX-DELIVERY-WBS.md), refining [Flow contract sections 9-10](../ux/DATA-RELAY-FLOW-FIRST-IA-IMPLEMENTATION-CONTRACT.md). This is no longer pending a generic second approval.

This bounded amendment supersedes prior Data-Flows-read-only/separate-editor-only UI restrictions, the five redundant goal cards and the old blanket NO new backend implementation restriction. Required five **logical** validation stages remain, as do Stream/Route/Destination identity/ownership, canonical processing order, RBAC, preserved URLs/data and Governance #362. Authorized contextual editing uses existing forms/APIs; bounded missing discovery/preview/revision/test-send support belongs to the same product and may be completed. No new DataFlow entity/runtime, auth relaxation, release permission or unrelated repository scope is inferred.

The authoritative delivery inventory has 9 milestones, 61 leaf WBS (4 plan/57 product), 35 promise and 10 comparator crosswalk rows. #354 is still the complete product roadmap; #413 selects the current UX task under UX_EXCLUSIVE_LOCK=ACTIVE. No promised outcome is silently removed or replaced by small widgets. Prior history/source evidence remains preserved, not current instruction or broad completion. Documentary registration and source existence are not installed/browser/receiver acceptance.

### Owner-directed Rust runtime data plane (#354/#466, 2026-11-27)

The owner instructed that the CPU-heavy runtime data plane be migrated from Python to Rust as an actual migration rather than a conditional proof of concept or benchmark. Python remains the control plane (API, UI integration, configuration, RBAC, governance); every runtime stage that reads or rewrites event payloads runs in Rust with no dual Python/Rust path. One Stream → Many Routes → Many Destinations and Route Processing as the only runtime are unchanged. The Master WBS C-PERF entry carries a dated amendment recording this decision; it supersedes the earlier "conditional fast-anything/Rust" and "Native NOT ADOPTED, Python candidate retained" framing in the WBS and in issue text for #354/#466. Explanation: [`rust-data-plane.md`](rust-data-plane.md); build: [`native-dataplane-build.md`](../development/native-dataplane-build.md). Implementation on a branch is not merge, deployment or release approval; production deployment and release need separate owner approval.

### Owner-directed native Linux install (2026-12-12; scope corrected 2026-12-17)

The owner designated native Linux managed by systemd as the sole active deployment roadmap, initially Ubuntu 24.04 LTS x86_64, Python 3.12 and PostgreSQL 16. The 2026-12-17 correction removes alternative deployment and comparative qualification from the active scope. The supported lifecycle is install, upgrade, rollback, backup, restore, uninstall and air-gapped install without conflicting with pre-existing PostgreSQL or nginx. Native product operations must not depend on container infrastructure; the PostgreSQL superuser dependency and protection-salt defect are addressed. The Master WBS C-NATIVE-1–20 is authoritative; [design and acceptance criteria](native-linux-install.md) and [candidate operator guide](../deployment/native-install-guide.md) are derived. Product features, delivery architecture and Python control plane / Rust data plane are unchanged. Actual host qualification and public effect activation remain pending; no deployment or release approval is implied.

2026-12-23 owner decision: Docker is removed from the product, deployment, development, test and CI. Native Linux (Ubuntu 24.04, Python 3.12, PostgreSQL 16, systemd, host nginx) is the only supported path.

### Owner-approved Governance navigation exception (#362, 2026-10-09)

The owner expressly selected **Option A** to resolve the same-layer conflict between the general UX Charter and Governance UX Charter. In Data Relay Control, a single `Governance` primary group remains an approved operational exception to the general top-level navigation anti-pattern. `Governance Dashboard` is its entry point; Violations, Quarantine, Approvals, Audit, Replay and Notifications stay operational drill-downs. `Governance Workspace` is an advanced, contextual, read-only Stream/Route view rather than an equally prominent primary menu entry, with existing authorized routes preserved. Policy configuration stays in Stream/Route/Wizard ownership.

Decision: [GitHub #362](https://github.com/datarelay-labs/datarelay-control/issues/362). Implementation: [Draft PR #414](https://github.com/datarelay-labs/datarelay-control/pull/414). This decision does **not** confer Browser BFS, two-user Full User E2E, merge or release approval; both user-test gates remain required on one final HEAD. The Source-of-Truth charters retain their original text; this explicit owner disposition resolves the bounded navigation conflict without changing unrelated UX authority.

## Historical / superseded material

The following are retained only for history or old-link resolution and must not drive new implementation:

- [`docs/master-design.md`](../master-design.md) — pre-charter Generic Data Connector master design; retained with a SUPERSEDED banner so old section links still resolve.
- [`docs/v1-readiness-checklist.md`](../v1-readiness-checklist.md) — pre-GA readiness snapshot.
- `docs/architecture/m13-*` and `docs/archive/historical-audits/` — point-in-time M13 audits/reviews.
- historical GA/RC release notes and checklists — release snapshots, not current product authority.
- [`docs/archive/legacy-design/`](../archive/legacy-design/) — superseded constitutions, indexes, guardrails, and design material.
- [`archive/retired-doc-mutators/`](../../archive/retired-doc-mutators/) — retired one-shot scripts that previously appended policy into multiple documents.

## Staging policy

`docs/source-of-truth/_incoming/` is local/transient staging and must not be tracked. Promote a source document only after an explicit comparison/decision, then remove or archive the incoming copy.

---

## Marketplace future product direction

Phase G / M29 Connector Marketplace & Ecosystem is post-v1 deferred. Existing implemented foundations are preserved where they remain runtime-safe, but Marketplace is not a Data Relay Control v1 release dependency.

Do not resume Harvester, AI Builder, Git/remote acquisition, Marketplace UI expansion, or Remote/Public Registry work until a future final Marketplace specification is explicitly approved.

Current Marketplace future-architecture reference:

- `docs/architecture/DATA-RELAY-CONNECTOR-MARKETPLACE-ARCHITECTURE-CHARTER-v1.0-DRAFT.md`

Marketplace reading order:

1. Product Charter, including the Marketplace addendum.
2. This Source-of-Truth Index.
3. Marketplace Architecture Charter.
4. `specs/049-template-registry/spec.md` Source Pack contract.
5. Current Connector Registry / Credential / Stream / Route runtime code and tests.
6. Historical `feature/post-m29-development` work only as re-audited reference; it is not merge authority.

Marketplace implementation must preserve Runtime Is Truth, One Stream → Many Routes → Many Destinations, current Connected Credential handling, reliability/checkpoint semantics, and the no-parallel-runtime rule.

Historical Marketplace migrations are not migration authority. Any new Marketplace persistence must start from the current Alembic head.


---

<!-- DATA RELAY CONTROL NATIVE MCP — OWNER DIRECTION 2026-12-12 -->

## Owner-approved Native MCP workstream (2026-12-12)

Native MCP is a required subsequent Control management surface, governed by the Product Charter addendum and [Native MCP Charter](DATA-RELAY-CONTROL-NATIVE-MCP-CHARTER.md). The charter owns the bounded architecture/acceptance contract; Master WBS and canonical #354 own MCP-01 through MCP-10. QUEUED_REQUIRED / NOT_STARTED. Existing exclusive UX/BFS/FUE priority and v1 release gates/accounting unchanged. Phase E/F not restored; Marketplace M29 deferred. No grant of new permissions, runtime fork or implementation claim.
