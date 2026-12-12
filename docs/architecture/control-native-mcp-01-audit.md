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

Python MCP SDK 2.3.0 was selected for an isolated experiment after pip index and SDK signature verification. SDK v2 uses MCPServer and supports Streamable HTTP. Production requirements, app.main, database, auth and docker configuration are unchanged. The separate venv resolved dependencies successfully (pip check PASS). The factory app/native_mcp/server.py only exposes static architecture metadata and is not mounted by app.main. It has no product data, identity, write or runtime access. The actual test starts Uvicorn on an ephemeral loopback port and uses the official SDK client. No public endpoint, no customer data.

Run in an isolated venv:

    python -m pip install -r tools/native_mcp_probe/requirements.txt
    python -m pip check
    python -m pytest -q -c /dev/null tools/native_mcp_probe/test_transport.py

RED: missing app.native_mcp module, pytest exit 2 after isolating from product DB conftest. GREEN: real initialize, list_tools, typed static call, denial of unregistered deploy_stream, independent reconnects, oversized body 413. Three tests passed on development server; exact commit re-run required after persistence.

## Next action

Complete the MCP-01 security design and prove an authenticated, read-only tool against actual Control services using isolated test identities and database, including current role/revocation and safe field projection. Only then admit more MCP-02 tools. Keep the existing public product service and Claude worktree intact. Real external-client E2E, public transport authentication, actual data receipt and all later MCP work remain NOT_PASS.
