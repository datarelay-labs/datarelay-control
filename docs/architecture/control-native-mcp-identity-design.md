# Control native MCP identity binding — design review

Status: proposed for review; no production auth change, grant issuer, or public
mount authorized or implemented by this document.

## Reviewed source evidence

- Control app/auth/role_guard.py: existing JWT signature/type validation and live
  user status, token epoch, role and MFA checks. app/auth/route_access.py owns
  target HTTP method/path permissions. Existing narrow route dependencies must
  continue to execute. app/auth/router.py whoami provides current authenticated
  identity and product capability flags; anonymous fallback is not MCP identity.
- Link 3ce588a996673f4ed638871c78dc74a499ed413f,
  lib/drlink_mcp_bridge.py: canonical resource, protected-resource and issuer
  metadata, authorization code/refresh resource binding and current per-operation
  policy evaluation. Reuse the lifecycle pattern, not Link's OS access grants.
- Reach 99652a691cd972929cf55308dc9290c267d852e9,
  poc/mcp/bound_identity.mjs and remote_gateway.mjs: connection-owned identity,
  current proof checks, invalidation on lost identity, bounded operations and
  positive result projection. Reuse separation of transport session and product
  identity; do not introduce a browser dependency into native Control.

## Proposed boundary

Use an MCP resource-specific OAuth grant following existing Control human
authentication and consent. The server-side grant record binds the canonical
resource, client, current Control user ID, token epoch and approved scopes.
The transport session is not itself authority. Never accept a web access JWT
as an MCP grant, pass an incoming MCP bearer through to REST, invent an
AuthContext, use an administrator service account or accept caller-supplied
role headers. Issuer and resource identity must come from trusted deployment
configuration, not untrusted request headers.

For every admitted tool, authenticate the resource grant, revalidate the
current product identity and applicable password/MFA state, then enforce the
existing target operation policy and route-specific checks through a reviewed
Control-owned dispatch interface. Fail closed on unavailable authority,
expiry, revocation, mismatch or disabled MCP. An observed role change must
not leave a stale privilege available. No generic method/path/tool proxy.
Product capabilities are descriptive and do not automatically authorize
MCP mutations. The read-only tool catalog remains separately allowlisted.

Authorization-code flow with PKCE S256, strict redirect validation, canonical
resource binding and current grant checks is the proposed initial direction.
Exact issuer storage, registration/CIMD compatibility, grant TTL, refresh
rotation and revocation implementation are not selected or qualified here.
Review existing auth lifecycle and SDK support before changing production
authentication or permissions. Do not duplicate a credential database
without demonstrated need.

## Qualification gates

1. Separate disposable test identities and database; no operator credentials.
2. Real remote-client resource authentication and negative audience/client,
   invalid/expired/revoked grant, role change, MFA, forced password change,
   disabled account, missing identity and unavailable authority tests.
3. Every admitted tool maps to an explicit reviewed product operation; typed
   output excludes unnecessary credentials and customer payloads.
4. Disabling MCP prevents new operations without interrupting existing
   streams or existing product API/UI. No public activation before review.
5. Real external-client compatibility, installed lifecycle, audit and exact
   HEAD CI remain separate acceptance gates.

The existing isolated SDK provider is test-only and is not a qualified
implementation of this boundary.
