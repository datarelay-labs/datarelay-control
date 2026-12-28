# Native Control MCP — MCP-01 source audit and transport probe

Date: 2026-12-12. Status: **PARTIAL — source inventory and isolated real SDK transport PASS; authenticated product integration and client acceptance not yet implemented.**

Source baseline: Control documentation candidate a6af7957a79b9142af4dc2d38b9af7abd97d631d (main-v2 base d909b32ae61360bf7a34490cfab0d2803cc2b193). Link main c97f35eb62d75c2269a18754402a90af0ca0eb97; Reach main 99652a691cd972929cf55308dc9290c267d852e9. This is a bounded MCP-01 design/probe, not a competing active product lane or approval to change authentication, permissions, current live services, or production. Preserve #413's current UX/BFS/FUE worker and gates.

## Source inventory

Run from the repository root:

    python3 tools/native_mcp_probe/inventory.py

The AST inventory counted 268 GET/POST/PUT/PATCH/DELETE route decorators across 16 selected router modules on the baseline. This counts decorated handler registrations, not unique external URLs or qualified capabilities; duplicated paths and methods are possible. Actual mounted prefixes are in app/main.py. Inspect request/response models, service side effects and existing per-route dependencies before any tool is admitted.

| Module | Decorators | Candidate use |
|---|---:|---|
| connectors | 7 | CRUD, auth check |
| connector_templates | 1 | materialization |
| connectors_registry | 4 | catalog/detail/resources; no reload by default |
| templates | 10 | template list/detail/drafts/inference/instantiate |
| sources | 5 | source config |
| streams | 8 | stream config/start/stop |
| destinations | 9 | config, connection and bounded test send |
| routes | 5 | route config |
| mappings | 5 | mapping config |
| enrichments | 5 | enrichment config |
| runtime | 148 | UI config/save, effective route rules, preview, API test, snapshots, health, logs, Run Now |
| validation | 15 | validation config/results and operations |
| governance | 2 | dashboard/summary (additional domain routers not counted here) |
| audit | 2 | audit read |
| auth | 10 | existing login/MFA/refresh/logout/whoami; not direct MCP tools |
| platform_admin | 32 | config history/diff/rollback preview; sensitive admin operations excluded |

## High-value existing contracts

Relative to mounted API prefixes (default /api/v1):

- /connectors: list/create/get/update, operations summary and auth-check.
- /templates/drafts/preview-inference and /templates/{template_id}/instantiate: investigate declarative onboarding reuse, not Marketplace restart.
- /runtime/api-test/http, /api-test/database-discovery, /api-test/connector-auth (under runtime): existing discovery/connection paths; verify outbound effects, secrets, limits and authorization before exposure.
- /runtime/streams/{id}/ui/config and /ui/save, /runtime/routes/{id}/ui/config and /ui/save: preferred persisted UI parity candidates.
- /runtime/preview/final-event-draft, /preview/e2e-draft, /preview/route-delivery: existing preview paths; prove actual no-send/no-checkpoint behavior.
- /destinations/{id}/test-delivery: existing bounded delivery; explicitly distinct from preview.
- /runtime/streams/{id}/run-once, /start, /stop, /operational-snapshot, /health/stream/{id}, /logs/search and /runs/{id}/trace: deployment and diagnostics candidates.
- /admin/config-versions/compare, /config-versions/{row_id}/safe-rollback-preview and /apply-snapshot: existing revision contracts; do not infer generic safe rollback from path presence.

## Reuse decisions

| Reference | Observed implementation | Reuse / avoid |
|---|---|---|
| Link lib/drlink_mcp_bridge.py | Python Streamable HTTP, modern stateless and classic initialize, static bearer/OAuth 2.1, PKCE, protected-resource metadata, current AI Access evaluated per call | Reuse protocol/auth lifecycle and negative-test patterns; not OS command, identity grants, custom HTTP server or Link policy database |
| Reach poc/mcp/package.json, remote_gateway.mjs, bound_identity.mjs | Node SDK 1.32.2 in main PoC; OAuth gateway, trusted native binding, bounded grants and current native identity proof | Reuse client interoperability, identity binding, revocation and audit patterns; not Node runtime/browser account impersonation. Main PoC inspection is not deployed Reach qualification |
| Control app/main.py, app/auth/role_guard.py, app/auth/route_access.py | FastAPI, current JWT account epoch/status/role/MFA verification, exact route/method evaluator, narrow role dependencies; dev-header/anonymous fallback under test settings | Reuse live identity and existing authorization at target operation; MCP must never use dev fallback, generic POST role checks alone or cached JWT claims alone |

## Security and contract gaps before product mount

1. A tool call is POST at a single MCP path, unlike existing per-operation REST routes. Enforce existing target method/path permissions and narrow dependencies for each explicit tool action. Do not broadly bypass role_guard_middleware. The transport authenticates; authorization remains Control-owned, verified for every call, including revoke/role change/MFA/password-change/DB failure.
2. Existing web JWT is not automatically an MCP resource grant. Select a resource-bound OAuth design with human Control login/consent and current user mapping after security review; no token passthrough, fabricated AuthContext, stored user passwords, global administrator service account, dev-header trust or anonymous-admin fallback. No production auth/role changes in this probe.
3. ConnectorRead includes free-form auth, common_headers, URLs and payload_preview fields; write schemas contain actual secret-valued fields. Never directly export ConnectorRead, raw config, raw logs or OpenAPI operations as MCP tools. Use per-tool typed positive output projections, credential/connector references, bounded samples and explicit user permission. A grep for Connected Credential in app did not establish a dedicated reusable credential entity in this baseline; audit actual connector/source credential ownership and supported authorization flow rather than promise one.
4. Keep preview/no-side-effects, test-send, deploy and rollback separate. Inspect revision and concurrency constraints at each target. No direct database writes; no broad generic request proxy; no administrative delete/reset/credential/permission actions in initial tool catalog.
5. Production package selection, OAuth metadata/DCR/CIMD/redirect validation and compatibility with existing ingress are not yet qualified. Do not advertise a URL or mark client integration supported until verified. Keep actual public endpoint disabled/unmounted pending design and authorization.

## Probe

Python MCP SDK 2.3.0 was selected for an isolated experiment after pip index and SDK signature verification. SDK v2 uses MCPServer and supports Streamable HTTP. Production requirements, app.main, database, auth and deployment configuration are unchanged. The separate venv resolved dependencies successfully (pip check PASS). The factory app/native_mcp/server.py only exposes static architecture metadata and is not mounted by app.main. It has no product data, identity, write or runtime access. The actual test starts Uvicorn on an ephemeral loopback port and uses the official SDK client. No public endpoint, no customer data.

Run in an isolated venv:

    python -m pip install -r tools/native_mcp_probe/requirements.txt
    python -m pip check
    python -m pytest -q -c /dev/null tools/native_mcp_probe/test_transport.py

RED: missing app.native_mcp module, pytest exit 2 after isolating from product DB conftest. GREEN: real initialize, list_tools, typed static call, denial of unregistered deploy_stream, independent reconnects, oversized body 413. Three tests passed on development server; exact commit re-run required after persistence.

## Next action

Complete the MCP-01 security design and prove an authenticated, read-only tool against actual Control services using isolated test identities and database, including current role/revocation and safe field projection. Only then admit more MCP-02 tools. Keep the existing public product service and Claude worktree intact. Real external-client E2E, public transport authentication, actual data receipt and all later MCP work remain NOT_PASS.


## 2026-12-15 — WP-MCP-A product integration slice

Owner directed large work packages and immediate execution of the first
package. Preserve the ten normative MCP acceptance items; group the execution
queue into A (01–02), B (03–05), C (06–08), D (09–10). Native Installer and
formal UX/BFS/FUE are independent existing lanes, not retired by this request.

The MCP candidate is based on the exact #470 transport probe merged with
the qualified Rust integration candidate #472. The single WBS append conflict
retains both amendments. No deployed product, authentication implementation,
permissions, product requirements, UI or Rust runtime changes.

- Inventory projection: typed connector/source IDs, supported connector/source
  types and stream count only. Bounded output (max 100 items); existing catalog
  read still loads its complete result, so scalable source pagination is a
  subsequent requirement, not a qualified performance claim. No free text,
  endpoints, authentication or samples exported.
- The SDK inventory factory is deliberately unmounted and has no default
  provider. The integration fixture binds a TEST product identity internally,
  exercises the actual existing Control GET /connectors/ route and middleware
  for each call, and projects the result before returning it. No incoming
  MCP bearer is passed to the product. No production OAuth mechanism is
  implemented or asserted. Provider errors are replaced with a fixed message.
- Isolated native PostgreSQL with test-only catalog and dedicated venv; actual
  SDK Streamable HTTP calls exercise current product auth. Revoke/token epoch,
  role change, MFA, missing/forged identity and disabled account checks run
  while retaining the same client session. No exposed write tools.
- Remaining A: resource-bound OAuth/current principal binding and reviewed
  per-operation dispatch, explicit fail-closed mount and disable behavior,
  typed schemas/capabilities/knowledge and bounded product inventory beyond
  the first connector projection. Separate approval required for actual
  credential/permission boundary changes; no public activation.

Run projection tests without MCP SDK in the product test environment:
```bash
python -m pytest --noconftest -q tests/test_native_mcp_inventory_projection.py
```

For SDK integration use a separate Python 3.12 venv with the product
requirements including the qualified Rust wheel and pinned probe SDK.
Use a fresh allowlisted native PostgreSQL test catalog, never operator data.
Set both TEST_DATABASE_URL and DATABASE_URL to that fixture before importing
product code, with isolated GDC_RUNTIME_DIR and GDC_STREAM_RUN_LOCK_DIR:
```bash
PYTHONPATH=. python -m pytest -q -c /dev/null tools/native_mcp_probe/test_transport.py tools/native_mcp_probe/test_inventory_integration.py
```


## 2026-12-15 — WP-MCP-A catalog qualification

The preceding catalog test write/execute request was blocked by platform
safety inspection. On the next owner continuation, the same DataRelay tool
and target accepted the normal retry; no alternative execution path was used.

The isolated catalog factory now exposes seven read-only tools: connector,
source, stream, destination and route inventory, current product capabilities
and supported schema types. The target operation enum resolves only fixed
GET paths. Existing product authorization is exercised at each target.
The capability projection requires authenticated current identity and no
forced password change; it never grants MCP write access. Enum vocabulary
comes from existing Pydantic product schemas, not a second capability list.

New unit contract: 8/8 PASS. Actual MCP SDK / Control REST fixture: 2/2
scenarios PASS, including the previous connector regression and the seven
catalog tools with a Viewer fixture, unknown write tool rejection, and all
seven reads denied after token-epoch invalidation in the same client session.
The private native PostgreSQL 16 fixture shut down successfully. No actual
MCP OAuth grant, public endpoint, production authorization or permission
change was implemented. Projection paging bounds output only; backend
source pagination, template inventory, detail/schema and knowledge contracts
remain open. The proposed resource-bound design is documented separately in
control-native-mcp-identity-design.md.


## 2026-12-15 — WP-MCP-A template/schema/knowledge qualification

Normal retry of the preceding blocked DataRelay request succeeded on owner
continuation. Three read-only tools extend the isolated catalog to ten:
list_template_inventory, get_authoring_schema and get_product_knowledge.
Template summaries are retrieved through the existing Control GET route
and positively projected to validated identifiers and source/auth types.
Eight static Pydantic model references cover stream, route and destination
create/update and protection/classification rules. They are bounded schema
metadata, not complete validation contracts or executable mutation tools.
The knowledge reference records the current MCP charter architecture;
no external vendor text or customer configuration is used.

Actual SDK -> existing Control REST fixture: 2/2 scenarios PASS on the
private native PostgreSQL fixture, including the ten tools, static template
registry equality, eight schema references, unknown schema rejection,
and all ten tools denied after token-epoch invalidation. Unit tests cover
schema equivalence, bounded outputs, template identifier validation,
and charter invariants. No public resource OAuth issuer, authentication
or permission change, deployment, or product mount. The fixture database
and owned processes were shut down. Remaining: real resource-bound
identity and per-operation dispatch, backend pagination, further detailed
connector/config schemas and live authorization/role matrix, external-client
and installed-runtime qualification. This is not MCP-02 final acceptance.


## 2026-12-15 — WP-MCP-A product pagination

Existing authorized product GET routes support optional page_limit (1..100)
and page_offset (0..1,000,000, requires limit when nonzero). Unpaged responses
retain their existing list shape/order, and the full connector catalog retains
its cache/pool behavior. Paged responses use X-Total-Count, while connector
pages bypass the whole-catalog cache and use its isolated catalog pool.
The five database-backed families limit the primary SQL row query before
serialization; the static template registry slices its existing summaries.
Source and route list reads now use the established bounded read-only
database dependency. The MCP provider must return an actual bounded page;
oversize/inconsistent results fail rather than being silently sliced.

This limits primary rows and MCP output, not all associated-object fanout or
database work: counts may scan indexes/tables, connector source and
destination usage expansion is still per selected parent. Offset pagination
is not a snapshot across concurrent configuration mutations; count/page
inconsistency is rejected when detected, not a guarantee of consistent
multi-page reads. No route authorization changes, new public mount, or
credential changes.

Evidence: 38/38 pure projection/catalog/knowledge and page-bound contract
tests; isolated SDK/REST 3/3 before moving the SQL regression to the
normal backend suite; standard backend 14 existing CRUD/catalog regressions
passed, new SQL test initially failed to observe source statements with
instance-specific listeners, then 1/1 passed using a class-scoped SQLAlchemy
Engine listener that is removed in finally. All three private database
fixtures stopped and were removed. Prior failure evidence retained.


## 2026-12-15 — expanded static authoring schemas

Expanded eight references to 23 existing product Pydantic models. Added
Connector/Source create and update, stream/route mapping and enrichment,
route formatter, deduplication, incremental-fetch and stream/route
governance rule models. The entire serialized reference is capped at
16 KiB (largest current connector_update reference 13,252 bytes); no
truncation, caller-selected model import, customer data, or live credential
default. Static schema names of credential fields are not credential values,
and future write tooling must use existing authorized credential flows.
The references intentionally do not claim runtime validator completeness.

32/32 schema/knowledge tests PASS; actual isolated SDK/Control API
regression 2/2 PASS including all 23 schema references and existing
same-session revocation checks. Private native database stopped/removed.


## 2026-12-15 — SDK protected resource binding slice

Reused the ten-tool catalog factory with explicit SDK AuthSettings and a
trusted verifier/provider boundary. Test-only grant lookup; no OAuth issuer
or actual authentication change. The same real SDK integration suite now
has 3/3 passing scenarios. The new scenario proves protected-resource
metadata, ten negative transport admission cases, isolated Viewer/Operator
principal dispatch, grant removal, and current Control token epoch rejection.
All fixture processes and the private PostgreSQL cluster stopped/removed.
See the resource identity design for exact scope and remaining acceptance.


## 2026-12-15 — persistent grant lifecycle slice

Added unmounted explicit PostgreSQL GrantStore and optional SDK verifier.
21/21 lifecycle tests and one targeted real SDK/Control REST scenario
PASS (three previously qualified SDK scenarios were not repeated).
Opaque proof digests, PKCE S256, bounded expiry, one-use code and rotating
refresh/replay family revocation are proven on private native PostgreSQL.
Adapter recreation preserves state; this is not a host/database restart
qualification. Test consent and current-identity callbacks are explicit.
Separate metadata is not installed into the product. No real OAuth
issuer, production credential/permission change, product mount or migration.
Review the identity design for provisional policy decisions and unqualified
lifecycle/issuer/dispatch requirements. MCP-01/02 remain partial.


## 2026-12-15 — isolated OAuth HTTP wire slice

Added oauth_probe.py and dedicated actual HTTP/SDK integration tests.
7/7 PASS, including six registered redirect negatives and a combined
authorization/code exchange/SDK read/refresh/revocation scenario. SDK
metadata/token models reused, narrow HTTP adapter keeps original verifier
and resource available for GrantStore. Explicit pre-registered public
clients and one-use fixture consent only; no actual user login UI,
dynamic registration, CIMD, public route, permission change or deployment.
The production issuer approach and compatibility still require review.


## 2026-12-15 — persistent consent and existing login/MFA regression

16/16 consent contract tests plus 28/28 grant lifecycle regression
PASS on private native PostgreSQL. Eight OAuth wire cases PASS, including
actual Control login and enrolled MFA recovery-code verification flows,
persistent single-use consent, session/request binding, HTTP token
exchange, MCP SDK read, refresh and revocation. No production auth code
or schema change. Consent approval and authenticated browser-session
establishment remain fixture-owned; actual interactive UI and CSRF
integration, client registration and exact CI remain unqualified.


## 2026-12-15 — approved client registry slice

Persistent explicit approval registry and bounded public metadata
contract with pre-obtained CIMD import. Optional isolated DCR wire route
and persistent lookup used in the existing normal-login/MFA integration
fixtures; HTTP/SDK 8/8 PASS. Exact registered redirect binding and CIMD
identifier equality checked; metadata/registration grants no product access.
Automatic CIMD discovery, outbound fetch policy, metadata change and
revocation lifecycle, rate limiting, production registration consent/UI,
mount and exact HEAD CI are not qualified. No existing product auth
implementation or production schema change.
