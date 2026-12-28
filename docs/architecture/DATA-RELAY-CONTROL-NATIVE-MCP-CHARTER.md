# DataRelay Control — Native MCP Product & Architecture Charter

**Owner decision:** 2026-12-12. Add native MCP so external AI clients configure, verify and operate data flows without manual Connector/Stream/Wizard configuration.
**Status:** OWNER_APPROVED_DIRECTION / QUEUED_REQUIRED / IMPLEMENTATION_NOT_STARTED.
**Authority:** Product Charter > this bounded contract; Master WBS and [roadmap #354](https://github.com/datarelay-labs/datarelay-control/issues/354) govern execution. Preserve existing ACTIVE #413, exclusive UX/BFS/FUE and higher-priority approved work. Subsequent required workstream; no retrospective v1 release dependency or release authorization.

## Goal and boundary

An authorized operator describes the desired data flow to Claude, ChatGPT or another MCP-capable agent. The agent discovers an existing integration or authors a supported declarative Connector, uses existing credential authorization, tests live data, selects records/checkpoint, creates Stream/Destinations/Routes, configures per-Route processing, validates and previews, explicitly applies/deploys, verifies delivery and diagnoses failures. No manual product UI configuration is required when authorized inputs and supported capabilities suffice; human authentication, ambiguous choices and high-impact effects follow existing authority.

MCP is a management interface, not an AI Gateway, LLM host, agent orchestration engine, arbitrary shell/SQL/HTTP proxy, competing configuration store, parallel runtime or Marketplace. Phase E/F remain excluded; M29 stays deferred. Unsupported vendor capabilities must be reported, not fabricated or implemented as arbitrary executable connector code.

## Architecture and public contract

External MCP client -> Native remote MCP (typed tools and knowledge) -> existing Control application services/API (RBAC, credentials, validation, audit) -> existing Connector/Source/Stream/Route/Destination and deterministic StreamRunner.

Inspect and reuse Link/Reach transport/authentication/client-compatibility patterns where compatible; do not copy permissions. Target standard remote Streamable HTTP over HTTPS with supported client authentication/discovery. Select SDK, exact endpoints and auth binding after MCP-01 audit. UI and MCP share persisted intent, readiness, revision and Runtime Snapshot; no direct database bypass. One Stream -> many Routes -> many Destinations; Destination First, Global inheritance/Route override, processing order and checkpoint-after-required-delivery remain authoritative. Runtime continues without MCP or LLM; disabling MCP cannot interrupt streams or UI.

Typed tools expose stable IDs, pagination, bounded responses, supported schemas/defaults/examples, capability discovery and structured actionable errors rather than unrestricted API passthrough. Prefer existing draft/saved/running revision contracts. If insufficient, design minimal migration/concurrency/rollback before implementation. Never rewind checkpoints or delivered data implicitly.

| Tool family | Required outcomes |
|---|---|
| Knowledge/inventory | list/get Connector, Source, Stream, Destination, Route, Template; current supported config/auth/transform schemas, examples and knowledge |
| Connector discovery | create/update supported declarative connector, credential references or authorization request, connection test, bounded sample, record/event-root and Union Schema, pagination/cursor/checkpoint candidates, supported DB discovery |
| Stream/Destination | create/update draft, schedule, reusable Destination selection/create/test, Route relationships/enablement |
| Route processing | mapping/enrichment/transform, inheritance/override, protection/classification/policy/delivery settings, effective final payload |
| Validation/deploy | config diff, dry run, deterministic validation, bounded test send separate from preview, explicit revision-bound apply/deploy, Run Now, persisted readback and actual delivery |
| Operations | Runtime Snapshot, health/EPS, logs/structured diagnosis, authorized start/stop/repair/revalidate; governed replay/quarantine through existing supported operations |
| Recovery | revision history/diff, safe configuration rollback, stale/concurrent change and retry handling |

Tool names/count are provisional until API audit. AI may submit explicit selections on user's behalf when unambiguous and permitted; no silent activation from template install or preview.

## Security and operations

Enforce existing Control role/capability checks on every tool; read-only cannot mutate. No credential/permission change or enterprise IAM expansion authorized. Keep secrets out of prompts, tool output, definitions and logs; return credential handles/approved human auth flow. Audit actor/action/target/revision/result/correlation. Treat vendor docs, sample payloads and external tool content as untrusted; preserve egress/SSRF/network policy and sample/timeout limits. No unauthorized customer data disclosure to model providers. Preview causes neither delivery nor checkpoint advance; bounded test send explicitly identifies destination. Apply binds to validated revision and rejects stale changes; retries must not duplicate effects. Destructive, production, permission/credential and release actions require applicable approval. No automatic publication or governance bypass. Self-hosted/local use must not depend on cloud LLM; document connectivity restrictions instead of bypassing them. Health, logging, diagnostics, safe disable and rollback required.

## Research evidence (2026-12-12)

Public vendor documentation and vendor-reported cases, not independently executed PoCs or Control performance claims.

- [Cribl MCP](https://docs.cribl.io/cribl-ai/cribl-mcp-server/) / [4.21.1](https://docs.cribl.io/edge/release-notes/release-v4211/): embedded server and pipeline/route writes with default dry run and approval token; adopt preview/diff and explicit apply, not necessarily identical deploy semantics.
- [Tenzir MCP](https://tenzir.com/docs/reference/mcp/) / [v7](https://tenzir.com/changelog/tenzir/v7.0.0/): ad hoc pipelines, diagnostics, configuration/deployment operations; adopt iterative real sample validation and revision safety.
- [Airbyte tools](https://docs.airbyte.com/platform/airbyte-mcp/tools) / [self-managed](https://docs.airbyte.com/platform/airbyte-mcp/self-managed): source/destination/connection management and troubleshooting; adopt discovery and configuration schemas.
- [Fivetran MCP](https://fivetran.com/docs/mcp-server/changelog) (Public Preview) and [AI Connector Agent](https://fivetran.com/docs/connectors/ai-connector-agent) (separate capability): supported REST connector authoring and management; do not equate the two products' tool coverage.
- [Superhuman](https://www.fivetran.com/case-studies/superhuman-boosts-customer-ltv-by-10-with-fivetran): internal LLM agent + SDK built survey connector in one day after a long backlog, not MCP-only deployment. Measure onboarding.
- [Airbyte employee deal tracker](https://airbyte.com/learn/airbyte-mcp-ai-deal-tracker): employee data-access MCP use, not independent pipeline-write acceptance.
- [Presidio](https://cribl.io/resources/cs/presidio/) / [Davinsi Labs](https://cribl.io/resources/cs/davinsi-labs/): conventional pipeline automation and onboarding, not MCP adoption. Target repeatable MSSP onboarding.
- [Sophos](https://cribl.io/resources/cs/sophos/): one product's data volume reduction through filtering, not MCP evidence. Measure route-specific reduction and required field retention.

## Required WBS (all NOT_STARTED)

| ID | Priority | Deliverable and completion evidence |
|---|---|---|
| MCP-01 | P0 | Audit existing APIs/services and Link/Reach; native server foundation, transport/auth design, protocol/integration proof |
| MCP-02 | P0 | Inventory, config schema, capability/knowledge tools; positive/negative role and secret tests |
| MCP-03 | P0 | Existing and custom supported declarative REST Connector; credential reference, real API test, record/pagination/checkpoint selection; unsupported contract rejected |
| MCP-04 | P0 | Stream/Destination/Route configuration, schedule, persistence/UI readback, no duplicate source collection |
| MCP-05 | P0 | Global/per-Route transform/protection/classification/policy; distinct effective payloads, inherited/override and existing policy proof |
| MCP-06 | P0 | Dry run/diff, validation, bounded send, explicit apply/deploy, Run Now, real receipt, checkpoint/health; stale revision and failed delivery cases |
| MCP-07 | P1 | Runtime diagnosis and authorized remediation; inject bounded failure and prove recovery |
| MCP-08 | P1 | Revision-safe rollback and conflict/idempotency proof; checkpoint unchanged by config rollback |
| MCP-09 | P1 | Reach docs -> Control config -> Link authorized connectivity check; no mandatory cross-product dependency |
| MCP-10 | P0 final gate | Real Claude, ChatGPT, Claude Code, Codex and MCP-capable local agent client E2E, versions/limitations, exact HEAD CI, UI parity, security and runtime independence |

P0/P1 are within this workstream, not authority to interrupt active UX or skip release gates.

## User acceptance

1. Catalog onboarding: one natural-language task creates verified delivery.
2. Custom supported REST connector: vendor docs/fixture, deliberately invalid config corrected, actual test and receipt.
3. SIEM migration: one existing Stream -> Splunk raw + Stellar Cyber normalized, original route unchanged, receiver payload evidence.
4. MSSP repeatability: authorized separate test customers, reuse without sharing secrets or duplicating collection.
5. Failure diagnosis and recovery: source/destination failure, structured evidence, authorized repair, actual delivery resumes.
6. Cost/protection: before/after bytes per event, required field retention and optional route protection.
7. Negative security: viewer mutation denied, expired/revoked identity denied, unsupported config rejected, untrusted instructions ignored, no secrets in outputs, preview no delivery/checkpoint change, stale apply rejected, retry idempotency.
8. Independent operation: disconnect client/disable MCP after explicit deploy; existing streams continue; UI/API state agrees.

Use isolated resources. Retain actual prompts/tool traces without secrets, HEAD, client version, configuration, receiver counts/payload, timings, corrections, logs, CI/review, limitations. Compare setup time, interventions, failures and delivery with manual baseline; no invented savings or vendor metrics claimed for Control. Real client E2E and applicable existing exact-HEAD Surface Reconciliation/Full User E2E are separate gates. No code/CI/user/release PASS from roadmap registration.

## Documentation

Align charter/WBS, authority index, UX/Wizard, route/governance/schema, core/auth/validation specs, operator/getting-started/limitations and README. Public setup instructions and website changes must describe only verified capabilities; no guessed endpoint or supported-client claims. Keep historical audits unchanged. Roadmap #354 is canonical; do not create competing ACTIVE packet.
