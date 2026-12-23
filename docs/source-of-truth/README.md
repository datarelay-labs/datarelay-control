# Data Relay Source-of-Truth Documents

This directory contains the product/UX documents explicitly designated as current by `docs/architecture/source-of-truth-index.md`.

Presence in this directory is not, by itself, an authority rule. The index defines the current set and hierarchy.

## Current designated set

| Role | File | Filename version | Internal header version | Integrity note |
|---|---|---:|---:|---|
| Top-level product charter | `PRODUCT-CHARTER-Version-1.2.1-FINAL.txt` | 1.2.1 | 1.2.1 | aligned |
| Product roadmap / milestone plan | `MASTER-WBS-Version-1.2.1-FINAL.txt` | 1.2.1 | 1.2.1 | aligned |
| UX charter | `DATA-RELAY-UX-CHARTER-v1.2.1-FINAL.txt` | 1.2.1 | 1.1 | **metadata mismatch — do not infer a version rewrite** |
| Stream Wizard UX charter | `DATA-RELAY-STREAM-WIZARD-UX-CHARTER-v5.2-FINAL.txt` | 5.2 | 3.0 | **metadata mismatch — do not infer a version rewrite** |
| Governance UX charter | `GOVERNANCE-UX-CHARTER-v1.1-FINAL.txt` | 1.1 | 1.0 | **metadata mismatch — do not infer a version rewrite** |
| Governance Workspace UX charter | `DATA-RELAY-GOVERNANCE-WORKSPACE-UX-CHARTER-v1.1-FINAL.txt` | 1.1 | 1.0 | **metadata mismatch — do not infer a version rewrite** |
| Governance Workspace product spec | `DATA-RELAY-GOVERNANCE-WORKSPACE-v1.1-FINAL.txt` | 1.1 | 1.0 | **metadata mismatch — do not infer a version rewrite** |
| Governance / Transform policy | `DATA-RELAY-GOVERNANCE-AND-TRANSFORM-POLICY-DRAFT-v1.1-FINAL.txt` | 1.1 | 1.0 (Draft) | **status/version metadata mismatch; content retained unchanged** |
| Union Schema UX spec | `DATA-RELAY-UNION-SCHEMA-UX-SPEC-v1.1-FINAL.txt` | 1.1 | 1.0 | **metadata mismatch — do not infer a version rewrite** |

## Owner-approved UX content changes (2026-10-09)

The owner approved the Flow-First navigation and New Data Flow creation direction in roadmap #354. The existing designated UX Charter, Stream Wizard UX Charter, and Master WBS now contain explicitly dated, bounded amendments. Their filename and internal version/header metadata remain **unchanged**, including the intentional mismatches listed above. The change does not promote a new Source-of-Truth file, override the Product Charter, alter existing runtime objects, or constitute implementation/user acceptance. The authority map records this approved scope and points to the subordinate implementation contract.

## Owner-directed runtime amendment (2026-11-27)

On the owner's 2026-11-27 instruction, the Master WBS C-PERF entry (#354/#466) is amended in place with a dated amendment: the runtime data plane is migrated from Python to Rust as an actual migration (Python stays the control plane; no dual runtime path), superseding the earlier conditional proof-of-concept framing. Filename and internal version/header metadata remain **unchanged**. The amendment does not change the Product Charter, the delivery model or any release gate, and records implementation state only as implemented on branch, pending review and CI.

## Owner-directed native install amendment (2026-12-12)

The Master WBS Native Linux Install Program was introduced on 2026-12-12 and corrected by the owner on 2026-12-17: C-NATIVE-1 through C-NATIVE-20 are the active roadmap. Native Ubuntu 24.04 LTS x86_64, Python 3.12, PostgreSQL 16 and systemd are the sole deployment target. Comparative deployment work and alternative deployment qualification are excluded. Filename and internal version/header metadata remain unchanged. The amendment does not change the Product Charter, the feature set or delivery model. Design: [`docs/architecture/native-linux-install.md`](../architecture/native-linux-install.md).

2026-12-23 owner decision: Docker is removed from the product, deployment, development, test and CI. Native Linux (Ubuntu 24.04, Python 3.12, PostgreSQL 16, systemd, host nginx) is the only supported path.

## Rules

- The Product Charter is the top-level product authority.
- The Master WBS is subordinate planning authority and cannot expand product scope beyond the Product Charter.
- Domain-specific UX/product documents are subordinate to the Product Charter.
- Current implementation specs under `specs/` translate intended behavior into engineering contracts; they cannot override higher product authority.
- Code/schema/config/runtime/tests describe what exists now; implementation drift does not silently rewrite intended behavior.
- If current normative documents conflict, fail closed and request an explicit decision.
- Do not edit version/status metadata merely to make filenames and headers match; the current mismatch is recorded intentionally until an explicit source-document decision is made.

## Staging

`docs/source-of-truth/_incoming/` is transient local staging only and must not be committed. Imported documents must be compared, promoted deliberately, and then removed or archived.


---

<!-- DATA RELAY CONTROL NATIVE MCP — OWNER DIRECTION 2026-12-12 -->

Owner-approved Native MCP addenda (2026-12-12) are registered by the authority map; see [Native MCP Charter](../architecture/DATA-RELAY-CONTROL-NATIVE-MCP-CHARTER.md). Existing versions and historical decisions preserved. Planned, not implemented.
