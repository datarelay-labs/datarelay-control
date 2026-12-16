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


## SDK resource-server probe — 2026-12-15

Exact pinned SDK 2.3.0 source review confirms AuthSettings has explicit
validate_token_resource, required_scopes, issuer and resource settings;
AccessToken carries resource, client_id, subject and issuer claims, and
the authenticated request context is exposed by get_access_token.
Use those native SDK facilities, not a second HTTP authentication middleware.

The isolated build_resource_catalog_probe reuses the same catalog tool
registration. Its explicit trusted verifier callback must return an
AccessToken with canonical resource/issuer, nonempty client/subject/grant
identity and explicit future expiry. It fails closed on verifier errors;
SDK enforces control.read before any tool operation. Tool dispatch
revalidates the bound access context and passes only the immutable
principal (issuer/resource/client/subject/grant ID), never the incoming
bearer, to the trusted product adapter.

Actual qualification uses random disposable fixture grants in memory and
two test Control users with existing signed TEST product identities.
The fixture adapter maps the verified subject to its internally bound
test identity, and each operation executes the actual existing authenticated
Control GET route. It is NOT a production token exchange, OAuth issuer,
grant store, or credential bridge. No production mount/permission/auth
policy or user credentials were modified.

Real SDK and native PostgreSQL scenarios 3/3 PASS, including resource
metadata, absent/unknown bearer, wrong resource/issuer, absent scope,
expired/missing expiry, missing subject/grant ID, unavailable verifier,
distinct Viewer/Operator capabilities, no mutation grant, grant removal,
and product token-epoch invalidation during the same session. No input
bearer reaches the product adapter. Prior unmounted catalog regressions
also pass. The actual persistent resource grant lifecycle, authorization
code/PKCE/consent integration, registration, refresh/revocation, identity
binding to existing login/MFA, production dispatch and enable/disable
remain to be implemented and qualified; no public OAuth readiness claim.


## Persistent lifecycle candidate — 2026-12-15

The unmounted GrantStore uses explicit PostgreSQL engine and separate
SQLAlchemy metadata (no production Alembic migration or bootstrap change).
Two tables bind grant ID, issuer/resource/client, subject/epoch/role/MFA,
one read scope, exact registered redirect, PKCE S256 challenge, expiration,
revocation and generation. Opaque 256-bit random code/access/refresh
proofs are stored only by SHA-256 digest. A trusted consent/registration
adapter is mandatory; neither identity nor registered redirect is derived
from an untrusted request. An explicit current_identity callback and
enabled callback fail closed, with no default authority. This is storage
and lifecycle code, not an OAuth endpoint or a replacement login system.

Candidate policy choices, not owner-approved production defaults:
- Lifetimes are explicit constructor input (fixtures use code 30 s, access
  60 s, absolute grant 300 s). Refresh never extends absolute expiry.
- Serialize transitions at PostgreSQL READ COMMITTED by locking the grant
  row and re-reading the proof. Code consumes once; wrong client/resource/
  redirect/verifier does not consume a valid code. Code reuse rejects
  without automatic family revocation in this candidate; review policy.
- Refresh rotates the pair, invalidates earlier access generations, and
  a reused validly bound refresh proof revokes the entire family in a
  committed transaction. Concurrent legitimate refreshes can therefore
  revoke the winner; client serialization/recovery is an acceptance gate.
- Revocation is client/resource-bound; disabling denies while disabled.
  Re-enable allows still-valid grants in the candidate; final disable/
  revocation semantics require review.
- Proof retention/expired-grant cleanup, transaction timeout, multi-worker
  load/lock contention, schema migration/backup lifecycle, login/MFA/consent,
  client registration, HTTP OAuth endpoints, safe current-identity dispatch
  and production activation remain unqualified. Do not activate this module.
  The store currently locks the parent even for access verification; measure
  and review contention before making it a production read path.

Evidence: 21/21 native PostgreSQL lifecycle cases, including RFC 7636 S256
vector, hash-only rows, object recreation, single-use code, expiry, scope,
revocation, refresh reuse, concurrent code/refresh consumption, current
authority/disable and exception denial. The optional SDK
PersistentGrantVerifier bridges the stored Binding to SDK AccessToken,
while the existing resource catalog passes principal only to the adapter.
One additional real SDK / existing REST integration scenario passed:
issue via trusted fixture consent, reconstruct store and verifier, read,
rotate, deny old access, disable/re-enable, revoke, and deny after actual
test Control user token epoch changes. No issuer wire endpoint, actual
production login or permission change. The fixture adapter uses a
pre-bound TEST product identity, not a deployable token-exchange design.
Both private database fixtures shut down and were removed.


## Isolated HTTP issuer adapter — 2026-12-15

Reviewed the pinned SDK 2.3.0 authorization/token handler and provider
interface. The SDK checks PKCE before calling its provider, but its
exchange_authorization_code callback receives the loaded code object rather
than the original verifier/resource. To retain the existing GrantStore
atomic PKCE and resource checks, the isolated OAuth probe uses a narrow
HTTP adapter with SDK OAuthMetadata/OAuthToken models; it does not replace
the production authentication stack. Review SDK integration options before
adopting the adapter as a product issuer.

The probe publishes root issuer metadata, /authorize, /token and /revoke.
Only explicit pre-registered public PKCE clients are supported. Registered
redirects require HTTPS or loopback HTTP and exact string matching; no
dynamic registration, client secrets, CIMD fetch, remote redirect discovery
or automatic approval. Authorization calls a required trusted adapter that
consumes a single-use approval bound to the entire validated request, not
a caller-provided identity. The fixture implements server-side pre-approved
consent receipts; actual human login, MFA, CSRF/consent UI and approval
persistence are not implemented by this module. The existing Control user
is rechecked through the trusted fixture authority and product read path.

The wire contract requires explicit resource, scope and state at authorize,
explicit resource at exchange/refresh/revoke, S256 only, bounded form/query
and duplicate-field rejection. Errors have no credential or raw exception
details. Responses are no-store; successful authorization appends code,
state and configured issuer to the exact registered callback. Unknown or
cross-client revocation does not disclose token existence. This is a
deliberately restricted probe, not a general OAuth conformance claim;
external client compatibility, optional resource handling, DCR/CIMD,
registration policy and production consent/dispatch remain open.

Seven tests PASS (six invalid registered redirect cases and one real
loopback HTTP / SDK / Control REST scenario). The actual HTTP-issued
access token authorizes the SDK catalog, refresh invalidates old access,
and revocation denies access. Wrong client, resource, redirect, PKCE,
scope, consent binding/reuse and malformed/oversized requests reject.
No production issuer route, authentication change or deployment.


## Expired grant maintenance candidate

Added explicit retention_seconds and batch_size parameters (1..1000) and
an absolute expiry index. Internal prune_expired selects only expired
grants of the configured issuer/resource beyond retention, ordered and
locked with SKIP LOCKED; FK cascade removes their proofs. Proof generations
remain available for refresh reuse detection throughout the absolute
grant lifetime, including revoked grants. No default retention, schedule,
production deletion or exposed maintenance endpoint. The final policy,
audit retention and production schema migration remain unapproved.
28/28 lifecycle tests PASS (previous 21 plus seven retention cases);
verified bounded batch, active family preservation, replay history
retention, resource isolation, skipping locked rows and invalid bounds.


## Persistent consent and actual login/MFA fixture — 2026-12-15

The unmounted ConsentStore persists only receipt, canonical request and
session proof digests, with issuer/resource, subject/epoch/role/MFA,
expiry and used state. ConsentRequest is shared with the narrow HTTP
adapter without importing the optional MCP SDK into the persistence
module. The trusted caller must authenticate the human, establish the
browser session proof, validate registered-client/request binding and CSRF,
and obtain explicit approval before calling approve. There is no HTTP
approval endpoint or default authority. Atomic row-locked consumption
requires the same full request, same currently verified identity and
session proof; mismatched attempts do not consume the receipt. The
current-identity and enable callbacks fail closed.

Native PostgreSQL tests: 16/16 consent contracts and 28/28 grant regression
PASS. The actual HTTP/SDK integration now uses persistent approval receipts
rather than an in-memory dictionary and actual Control login JWTs rather
than directly issued fixture JWTs. Both normal login and an enrolled MFA
fixture (existing enrollment and recovery-code verification endpoints)
complete authorization, code exchange, read, refresh and revocation.
A pending MFA challenge cannot authenticate whoami or yield an access
token. Wrong session, changed request, repeated receipt and invalid
redirects are rejected. Eight wire cases PASS including both complete
flows and six existing redirect negatives.

Scope limitation: the fixture explicitly approves the request and binds
the authenticated test session before the wire call; it is not an
interactive browser consent UI or production session/CSRF adapter.
Existing product auth code is unchanged. Consent consumption and grant
issuance currently use separate transactions: failure after consent
consumption requires a new approval and cannot produce another code.
No automatic consent expiry cleanup, approved retention policy or
production schema migration exists yet. No registration endpoint or
CIMD integration. The remaining production-owned authority/dispatch,
client registration, real interactive login/consent, installed
enable/disable and external-client/exact-HEAD CI remain open.


## Approved client registration and CIMD import — 2026-12-15

Reviewed Link registration handler (3ce588a9), pinned MCP SDK 2.3.0
OAuthClientMetadata/OAuthMetadata, and IETF Client ID Metadata Document
draft-ietf-oauth-client-id-metadata-document-03:
https://datatracker.ietf.org/doc/html/draft-ietf-oauth-client-id-metadata-document-03
The draft requires the client identifier to match the document URL and
exact registered redirect validation. It remains an Internet-Draft.

The unmounted ClientRegistry requires an explicit metadata approval
callback, persists public PKCE client identifiers and exact redirect strings
under issuer/resource, and refuses duplicate registration rather than
silently replacing an approved CIMD document. DCR assigns a random opaque
client ID. CIMD imports already obtained and independently approved JSON
bytes, checking the exact HTTPS document identifier and a restricted public
client profile. The parser is bounded to 16 KiB and 16 redirect URIs and
rejects duplicate fields, unsupported auth/grants/scope, client secrets,
invalid redirects and untrusted IDs. Display metadata is untrusted and is
not fetched or used as permission. Existing grants and human consent are
separate from registration. Registry storage is separate candidate metadata,
not a product migration.

The existing isolated OAuth probe can use a trusted persisted lookup and
optionally register_client callback. Only when the latter is explicitly
supplied is /register exposed and advertised in issuer metadata; the
callback owns provisioning approval. The fixture approves only its known
test redirect. No unrestricted registration, production route, actual
operator policy or automatic external document retrieval is enabled.
Pre-imported CIMD identifiers can be used through authorize/token/revoke;
client_id_metadata_document_supported is intentionally not advertised.
No claim of full DCR/CIMD conformance: actual network retrieval including
DNS/IP/redirect/egress policy, document refresh/change review, client
revocation and grant invalidation, registration rate/capacity limits,
production approval/UI and public external client qualification remain
open. The candidate uses exact loopback redirect ports, explicit scope,
and a restricted public-client profile; interoperability needs review.

Actual OAuth SDK wire tests: 8/8 PASS with six redirect rejection cases,
a normal Control login flow using HTTP DCR and a Control MFA flow using
pre-imported CIMD, each with persistent consent, code exchange, SDK read,
refresh and revoke. No credentials or authorization granted by registration
alone. Private fixture only.

## Isolated CIMD HTTPS retrieval candidate

Draft-03 requires special-use address rejection and HTTP 200 without
redirect following. The candidate resolver requires a trusted caller's
authenticated state, validates the HTTPS document identifier, rejects
nonstandard ports and ambiguous path normalization, checks every bounded
DNS answer and connects to a checked numeric IP. A fresh HTTPX transport
uses the original TLS hostname and Host header, disables environment
proxies and redirects, rejects encoded responses, and caps the JSON body
at 16 KiB within a five-second asynchronous request deadline. The pinned
httpcore 1.0.9 implementation passes sni_hostname to TLS verification.
No additional URLs in metadata are fetched. The output is parsed metadata
only; registration still requires the existing explicit approval.

Tests use fake DNS and HTTP transport; they establish request construction
and fail-closed response handling, not real network/TLS interoperability
or production egress enforcement. The caller authentication flag is not
an authentication mechanism; a trusted product adapter must enforce
existing login/MFA before invoking this resolver. Public activation,
DNS concurrency/resource limits, network-layer egress policy, actual TLS
integration tests, metadata refresh/revocation and registration approval
remain open. No discovery advertisement or automatic enrollment is added.

### Real TLS transport qualification

The test-owned loopback server uses a generated certificate and actual
HTTPX/httpcore TCP/TLS/HTTP implementation. Test-controlled DNS and TCP
routing assert the selected numeric destination before connecting only to
the owned loopback listener. A fixture-only CA is trusted for positive
and wrong-host cases; certificate and hostname verification remain
enabled. Three cases pass: original SNI and Host with valid certificate
and exact metadata, trusted wrong-host certificate rejected before HTTP,
and untrusted certificate rejected before HTTP. This establishes real
TLS hostname handling and certificate verification in the installed
transport, not public DNS/egress interoperability. No production trust
configuration, resolver policy or public product endpoint changed.

### Trusted CIMD discovery and persistence candidate

The unmounted registry exposes an asynchronous explicit provisioning
operation, discover_cimd. The trusted caller supplies an authority callback
bound to the verified human session. Authority is checked before lookup
and external retrieval and again immediately before the existing metadata
approval and persistence path. A known identifier is rejected without
network activity; duplicate/concurrent insert attempts remain fail closed.
Retrieved metadata must bind to the exact requested CIMD identifier.
The existing approval callback still controls enrollment; retrieval
cannot grant Control access. Synchronous authority/DB calls run off the
event loop. The preflight and persistence checks are not a transactional
session-revocation mechanism; product-owned binding and concurrency policy
remain required before activation. No route or issuer metadata changes.

Native isolated PostgreSQL registry suite: 40/40 PASS, including six new
discovery cases with fixture-controlled retrieval: persistence/readback,
duplicate without second fetch, false/non-boolean authority, authority
loss during retrieval, and denied registration approval. The separate
three-case TLS suite qualifies actual TLS, not an integrated external
network/product login flow.

### Client revocation and grant invalidation candidate

The unmounted registry exposes an explicit trusted revocation operation.
An exact boolean authorization is required. A revoked registered client
retains its immutable registry row and a persistent issuer/resource/client
tombstone. The tombstone and revocation of existing grant families commit
in one transaction. Unknown or already revoked clients return false.
There is no public administrative endpoint, tombstone removal or
re-enrollment path. Revocation applies to the exact registered identifier,
not to every independently registered identifier controlled by a publisher.

Grant operations acquire a shared PostgreSQL transaction advisory lock
for the scoped client before acquiring any grant row lock. Registry
registration and revocation acquire the corresponding exclusive lock.
Under READ COMMITTED, grant operations observe committed tombstones and
deny new codes, code exchange, refresh and access verification. If a
grant operation completes before revocation, its output is unusable
after revocation commits. A previously admitted operation already in
flight is not cancelled by this store; product dispatch must define
the boundary for in-flight execution. Grant retention does not remove
the tombstone. Advisory lock key collisions can serialize unrelated
clients, not grant them authority. Lock contention/timeouts and tombstone
retention policy require production qualification.

Native isolated PostgreSQL registry and grant suite: 74/74 PASS,
including six new revocation cases (authority rejection, all proof
types, issuer/resource isolation, no re-enrollment or discovery fetch,
and concurrent code issuance/exchange/refresh/access verification).
No production migration, product authorization change or public
activation is performed by this candidate.

### Reviewed CIMD metadata refresh and version-bound consent

This supersedes the initial immutable-only CIMD registration policy for
active records. The isolated registry exposes a separate explicit
refresh_cimd operation. It requires a current trusted caller, fetches
through the bounded resolver, and reviews the exact validated client
name and redirect URI set against the approved snapshot. Reordering
identical URI strings is not a material change. Unsupported protocol
metadata fails validation; ignored descriptive fields remain unused.
An unchanged document keeps the current revision. A changed document
requires both a specific old/new review and the existing provisioning
approval. Rejected changes or retrieval failures leave the previously
approved profile unchanged; no automatic drift suspension, polling,
or reactivation of revoked clients is implemented.

A persisted client starts at revision 1; static fixture clients use
revision 0. Refresh commits the next revision and revokes all prior
grant families in one transaction under the existing exclusive scoped
client advisory lock. The snapshot is compared again under that lock
to reject stale/concurrent approvals. Grant issuance checks the
registered revision and current exact redirect under its shared lock.
Consent request digests include the client revision; the isolated
OAuth adapter passes that revision to grant issuance. Existing consent
from a prior revision cannot authorize a new revision. Revocation
remains permanent for that identifier. A new approved revision requires
fresh consent, including name-only changes (conservative candidate policy).
This does not cancel an already admitted in-flight product operation.

The approval and authority callbacks remain trusted integration
boundaries; they must not re-enter the same client lock. No product
session transaction, production migration, public endpoint or automatic
refresh is enabled. Rate/capacity, lock deadlines, refresh cadence,
drift handling and production operator UI remain qualification work.

Private PostgreSQL registry/grant/consent pytest output: 98 passed
(including seven new registry refresh cases and one consent revision
binding case). The 30-second tool wrapper timed out after pytest printed
its passing summary, before capturing its exit code or automatic
fixture teardown. The exact private PostgreSQL process was identified
and stopped separately; no fabricated exit status. Evidence:
cimd-revision.93icpr/test.log and qualification-note.txt.

### Durable client admission and bounded resolver work

The candidate registry requires an explicit AdmissionPolicy with bounded
window duration, registration attempts, retrieval attempts, total stored
client capacity, retrieval concurrency and abandoned lease duration.
A single durable admission row per canonical issuer/resource stores
the exact policy, separate attempt counters and bounded retrieval leases.
No request-selected identity/IP creates additional rows. Independent
registry instances sharing the database must use the same policy;
a mismatch fails closed. Policy migration is not automatic.

Registration attempts commit before metadata parsing and approval, so
failure does not refund the counter. Discovery charges registration and
retrieval budgets separately; refresh charges retrieval only. Capacity
is checked in the insertion transaction under the scope lock, before
the per-client lock. Revoked registry records still occupy capacity;
there is no implicit retention deletion or identity reuse. This is a
fixed window, not a sliding window; boundary bursts are possible.
DCR probe maps admission rejection to HTTP 429. This does not limit
unread/oversized request bodies, connection ingress, or per-caller fairness.

Retrieval acquires a durable lease before DNS/HTTPS. A successful
retrieval releases it, but failed/cancelled work keeps it until expiry.
Database time governs expiration, with rollback fail closed. Leases
bound admitted retrievals within each canonical scope; they are not
a mechanism for forcibly stopping a hung OS DNS syscall. To additionally
bound actual outstanding OS work, the resolver uses a dedicated bounded
executor with no backlog and a nonblocking slot reservation, returning
the slot only when the underlying concurrent future completes. Async
cancellation cannot free a still-running DNS worker slot. The isolated
candidate uses four DNS workers per process and a transaction-local
2-second PostgreSQL lock_timeout; these are provisional qualification
limits, not approved production sizing. Pool checkout, whole-request
deadlines, ingress rate policy, DNS OS timeout/process shutdown, scope
configuration changes, and production capacity sizing remain open.

Evidence: isolated PostgreSQL registry/grant/consent 108/108 PASS,
exit 0, PG stopped (client-admission.P9fx9K); actual isolated OAuth wire
8/8 PASS, exit 0, PG stopped, including DCR HTTP 429 (client-admission-wire.6zPxEz).
Resolver and real TLS suite 36/36 PASS including two new actual worker
cancellation/error slot tests. No public mounting, production migration,
permission change, release or deployment.

### Product-owned identity and consent integration — candidate design gate

Goal: authenticate the human with the existing Control access JWT, bind
consent to the verified access-session JTI and current registered revision,
and recheck actual product user status/epoch/role/password/MFA on grant
operations without keeping or minting a product JWT. Non-goals: no public
route/mount, SPA navigation changes, browser cookie/session authority,
new login, permission change, production schema/config or deployment.
Use the product JWT decoder, role vocabulary, product account/MFA tables
(read-only security-state projection), and existing route access policy.
Do not synthesize AuthContext or forward bearer tokens. The isolated
adapter is not an alternate source of product permissions: final product
integration must consolidate current-authority evaluation with the HTTP
guard, preserving its behavior, and invoke reviewed operation services
including route-specific authorization. Only the existing separate
candidate tables are written by ConsentStore/GrantStore. The current
adapter requires a verified access JWT for both consent approval and
consumption; a new JWT JTI requires a fresh consent. No implicit cookie
authentication or redirect navigation mechanism is added. Qualification
uses actual disposable Control login/MFA, wrong/missing/refresh bearer,
session mismatch, live account state, stale consent/client revision and
existing GET RBAC; no external client or browser UI acceptance claim.

The current candidate implements ProductAuthority and ProductConsentAdapter.
The human entry uses the existing signed access JWT decoder, rejects
non-access/ambiguous/absent bearer and developer-role fallback, compares
the current account and MFA state with a narrow read-only security-state
query, and binds the approval to a digest of the access JWT JTI. It does
not persist the JWT. The internal consent adapter checks the current
registered redirect and revision both on approval and consumption.
Current identity checks for grants no longer depend on retaining the
human JWT. The allowlisted read authorization preflight checks actual
current identity, existing HTTP RBAC and bounded catalog pagination.
The fixture still executes the existing REST route using its own
disposable product JWT; this is not the final token-free dispatcher.
No existing auth source, auth policy or product route is modified.

Important existing lifecycle behavior: Control's ordinary JWT refresh
increments platform_users.token_version. Because the current MCP grant
contract binds the product token epoch, normal Web JWT refresh also
invalidates existing MCP grants. A different access JWT at the same
epoch cannot consume the prior JTI-bound consent. Preserve existing
invalidation behavior; review the implications with the owner before
selecting any independent grant/session epoch or browser handoff.
The browser SPA stores its existing JWT in localStorage and ordinary
navigation does not send Authorization. An actual consent UI and a
reviewed same-origin approval/redirect protocol are still required;
do not claim the fixture's bearer-bearing GET is a deployable browser
OAuth flow.

### Shared read-service dispatch — candidate design gate

Goal: execute the existing six bounded catalog reads and capability
projection with a fresh MCP proof check per operation, without a product
JWT, internal HTTP request, service account, or fabricated AuthContext.
The existing GET handlers delegate to named shared read functions with
unchanged parameters, response models, dependencies and query behavior.
The candidate dispatcher uses those functions, existing bounded session
dependency and target GET policy, with only the verified grant binding
as identity. The current six GET routes have pagination/read-session
dependencies only; a regression test checks the actual product route
dependency graph. Any new route-specific policy requires review before
adding or changing dispatch. Positive projection occurs before returning
catalog rows to the MCP adapter. No generic HTTP/SQL proxy, write tool,
new product route, permission change, production migration, or browser
consent activation. Prove existing REST pagination and actual isolated
SDK login/MFA/catalog parity using nonempty disposable records and
negative proof/identity tests. No acceptance from a synthetic route.

Shared dispatch implementation: the six existing HTTP GET handlers now
delegate to named read functions retaining their previous queries,
serialization, pagination and dependency declarations. The isolated
ProductReadDispatcher uses these same functions with the existing bounded
read-session mechanism and product role policy. Product capability
projection uses the existing build_capabilities function. The dedicated
product SDK factory revalidates the exact opaque MCP access proof per
operation and compares the returned binding with the SDK principal before
passing the binding to the dispatcher. No web JWT, internal HTTP request
or synthetic product AuthContext is used in that dispatch. Only projected
inventory fields leave the dispatcher; the existing MCP projection also
validates the returned page. Current route-specific dependencies are
limited to the reviewed pagination/read-session dependencies; the
effective route graph is regression-tested, including included-router
dependencies. Future policy-bearing dependencies require review; this
test is not a runtime route-policy discovery mechanism. The existing
HTTP role guard is unchanged and the current authority projection still
requires consolidation review before production activation.

Qualification: isolated real OAuth/SDK tests for normal and MFA login,
six nonempty inventory page comparisons per scenario, grant lifecycle,
and existing REST pagination regression passed (9 passed, 1 dependency
inspection test failed because FastAPI 0.168.1 preserves included
routers instead of flattening them). Corrected only the inspection
test to inspect effective routes; affected rerun 1/1 PASS, 8 deselected,
exit 0. Both private PostgreSQL fixtures stopped. Evidence:
product-dispatch.caKfcq/test.log, test.exit and
product-dispatch-deps.* (targeted dependency test). This is split
qualification, not a complete single exact-HEAD test run. No public
product mount, deployment or permission changes.

### Proposed browser consent handoff (not implemented)

The existing Control SPA uses bearer JWTs and cannot supply an
Authorization header on external OAuth browser navigation. Prefer a
same-origin consent page that displays server-validated client and
request details, reuses existing login/MFA, and submits explicit
approval using the existing access JWT in an authenticated POST.
The server must bind approval to the exact request, current client
revision and verified access-session JTI, generate the authorization
code using the existing grant service, and return only the validated
registered redirect destination with server-generated OAuth parameters.
The UI navigates to that destination; no product JWT in the redirect,
URL, cookie, or client-facing result. Denial and stale/mismatched
requests must fail closed. A short-lived, single-use server-side
request reference, same-origin checks, bounded request parsing,
no-store/referrer controls and real browser navigation qualification
are design requirements. Do not alter existing JWT refresh/epoch
semantics, route guard or production permissions without applicable
review/approval. Actual page, request lifecycle, endpoint, and browser
E2E remain open; the existing probe's bearer-bearing GET is not a
deployable browser flow.

### Browser request lifecycle implementation gate

Implement only an unmounted request store and same-origin HTTP candidate.
A validated registered-client request is retained for a short explicit
lifetime with a bounded per-resource capacity. An opaque reference and
independent browser proof are hashed in storage. The browser proof is
not human authority. First authenticated review binds the request to
the actual product user/access-JTI; completion requires that same
session, exact browser proof, current client revision and explicit
decision. Approval consumes the request and inserts the code/grant
in one PostgreSQL transaction; denial consumes without a grant.
No code returned after failed commit, no replay on lost response.
No new product authentication or permission semantics, public mount,
production schema, or SPA activation. Candidate HTTP endpoints use
exact configured origin, no-store, bounded forms, HttpOnly SameSite
browser proof and fixed consent page path; no JWT in URLs or cookies.
Browser review/decision require actual access bearer and same-origin
POST. Browser UI integration is a distinct gate. Tests use private
PostgreSQL, actual product JWTs, concurrent completion, stale review,
scope isolation and redirect verification. Production policy, audit,
retention, ingress and browser E2E remain separate.

The unmounted BrowserConsent and browser_consent_http modules now
implement the bounded request lifecycle. Request reference and browser
proof are stored only as hashes; the full validated OAuth binding
(including state) is retained until completion or expiry. Review binds
the request to the current verified product access-JTI digest.
Approval requires review and the same browser/JTI; client revision and
redirect are checked under the existing client lock. Request deletion
and grant/code insertion share the same transaction. Denial deletes
without creating a grant; lost response requires a fresh request.
Capacity is checked under a scoped advisory lock, expired requests
are pruned on admission, and no implicit authorization is granted by
the browser cookie. The HTTP candidate redirects only to a fixed
same-origin consent page fragment and requires the configured exact
Origin and current product bearer for review and decision.
The cookie is HttpOnly, SameSite=Lax and Secure on HTTPS; loopback HTTP
is fixture-only. No product token is placed in the cookie or redirect.
The pending-request capacity bounds storage, not anonymous ingress
rate/fairness; production admission, active cleanup, audit, and browser
UI routing remain open. Same-browser tabs share a non-authority proof;
concurrent first visits without a cookie may require restarting a flow.
No actual SPA page or public mount is included in this commit.

Private PG browser-consent/grant/consent suite 50/50 PASS, exit 0,
including five new browser lifecycle/HTTP cases and existing 45
grant/consent regressions; private PG stopped. Evidence:
browser-consent.Zmn3xN/test.log and test.exit. The HTTP test uses
TestClient, not Chromium or real external client acceptance.

### Isolated SPA consent screen gate

Reuse the existing PlatformLoginPage, readSession, isSessionExpired
and product Button/Card styles. Keep the request reference in the
same-origin fragment, never put a JWT in navigation or a redirect.
Review/decision use fixed same-origin endpoints and the current access
JWT, no automatic token refresh; changed/expired sessions require a
new authorization flow after review. Display server-returned client
name, identifier, exact destination, resource, scope and revision.
Explicit approve/deny, one in-flight decision, no automatic replay.
Stop on password-change gate (normal product flow must finish first).
Reject a malformed or mismatched completion destination in the UI as
defense in depth; the server remains authoritative. No existing SPA
router modification or public mount while the candidate is unapproved.
Use an ephemeral loopback app with actual existing login/MFA endpoints,
existing login component and disposable data for Chromium qualification.

Candidate NativeMcpConsentPage uses the existing PlatformLoginPage and
stored-session access API, existing Button/Card, exact same-origin
review and completion POST, server-returned metadata, explicit decisions,
single in-flight completion, password-change stop and fail-closed
session/redirect checks. It does not refresh tokens or retry a decision.
No existing route, login flow, role guard, or production config changed.
The isolated entry point is not registered in the product SPA.

Isolated esbuild bundle using the installed rc.50-compatible frontend
dependencies: exit 0, 789912 bytes; evidence
consent-ui-final-build.OFrZQk/build.log and build.exit. This is a
transpile/bundle result, not a full TypeScript or production build.
The proposed Chromium E2E fixture creation/execution request was
rejected by the platform safety inspection before execution; the
fixture files were not created. No browser pass is claimed and the
rejected operation was not rerouted. Next: retry the same intended
authorized isolated browser qualification under the current approval
and safety conditions; complete UI/login/MFA/redirect and exact-head CI.

### Frontend and stacked qualification checkpoint

Actual isolated full Frontend typecheck and production build succeeded
on 7583a900, using copied matching package-lock dependencies in the
candidate worktree, not modifying the other worker's modules. The initial
dependency copy hit the remote 30-second timeout; a resumed copy completed.
npm was not installed on the host, so the same underlying commands
(tsc -b --force and vite build, Node 18.19.1) ran directly, both exit 0.
Vite build completed in 62 seconds; pre-existing chunk-size and browserslist
warnings remain. Evidence consent-production-build-node.wyHoF1.
The consent component is typechecked but remains unmounted; production
bundle success does not prove browser consent acceptance.

Normal same-tool Chromium fixture request retry was again rejected by
platform safety inspection before execution. No alternate execution path
or browser acceptance is claimed. Draft PR #473 is stacked against
existing #472 integration branch (7f55af71), limiting the candidate
diff to MCP changes instead of the 550-file combined main-v2 delta.
Original PRs and formal UX lane remain unchanged. Ordinary PR CI only;
the blocked Chromium fixture does not exist in this branch.

A separate CI dependency defect was found by source inspection:
browser_consent_http imported form helpers from oauth_probe, which
imports the optional MCP SDK. The unchanged bounded parsing, shape and
response helpers are now shared through SDK-independent wire_contract.
Ordinary backend tests need not install the optional SDK. Seven unit
tests pass, including fresh-process import isolation; actual existing
OAuth wire and backend consent regression 14/14 PASS, exit 0,
private PostgreSQL stopped (wire-contract-regression.hKaRz0).
This is not Chromium or external-client qualification. No permission,
authentication-policy, production, migration or deployment change.

### Product-bound authoring entry points

The isolated product-bound SDK application exposes three additional
read-only tools using the existing verified access proof on every call:
`validate_http_connector`, `get_saved_http_connector_reference`, and
`validate_http_discovery`. They reuse the existing Connector builder,
metadata-only saved Source reference and discovery request preparation.
Reference access checks existing Connector and Source detail GET role
policy. No credentials or saved URL are returned by reference lookup.
The initial generic HTTP no-auth validation profile is not the final
supported authoring scope. A validation result is not a network test,
mutation grant, or executable approval. No product route is mounted;
the existing read grant cannot authorize saving or deploying.

### Isolated configuration write journey

The typed registration function exposes Connector create, saved Source
discovery and disabled topology apply only to a host supplying explicit
trusted callbacks. It is not called by the read-grant resource server.
The disposable SDK test uses a real existing Control operator login,
existing REST Connector create and role middleware for exact fixture
operations, a single owned loopback HTTP sample, existing topology
review and atomic apply, and REST/SQL readback. Approval is test-specific
and bound to the exact fixture draft. The local test host is not an
authenticated public MCP endpoint. It establishes neither production
write authority nor an external-client deployment. No network sends
to configured Destinations or checkpoint advancement occur.

### Isolated processing journey

The same SDK fixture registers typed transform, governance, and saved
processing preview tools with explicit trusted callbacks. It uses existing
product review/apply services, existing operator authority, a single bound
source sample, and the saved no-send preview pipeline. The first route
inherits global mapping, enrichment and governance; the second overrides
them, with six persisted protection/classification/policy rules in total.
Preview returns only bounded counts and the delivery decision, not the
sample payload; fixture assertions inspect the actual internal mapped
events and classification results. No delivery, checkpoint advancement,
public write endpoint, or new permission is established. The existing
Mapping UI audit service now receives the authenticated request from both
REST and reviewed MCP apply instead of attributing the save to system.

### Isolated execution journey

Two additional typed tools register synthetic Destination test delivery
and one-cycle manual execution only when the host supplies explicit
authorized callbacks. The isolated SDK fixture owns both ephemeral UDP
receivers and the HTTP source. Explicit fixture approval enables the
Destinations and Routes through existing revision-bound product REST
updates; the Stream remains stopped. The test send uses the existing
reviewed synthetic delivery service and independently verifies three
receiver sequences against the delivery ID without advancing a checkpoint.
Manual run uses the existing REST Run Now and its runtime lock admission,
not an independent runtime. It verifies twelve actual received event IDs,
protection of the sample email, zero messages at the quarantined sibling,
committed quarantine and checkpoint state, and matching delivery log
route/run IDs. Repeated send and run calls are rejected by the fixture.
Adapter completion is not receiver attestation: independent receipt
assertions are test-owned. The execution registration is not mounted on
the read-grant resource. Manual Run Draft carries Stream revision;
full public authorization, reviewed context binding, durable idempotency,
external egress/receipt authority and scheduled Deploy remain unqualified.

### Runtime diagnostics

The same isolated product-bound read-grant SDK application exposes
`get_stream_runtime_health`, `get_stream_runtime_metrics` and
`get_stream_runtime_logs`. Each invocation revalidates the exact
access proof and current account and applies the existing Stream detail
and corresponding runtime GET role policy. The tools reuse the existing
stats-health, metrics and log-search services, with bounded metadata
projections and explicit route truncation. No payload samples, checkpoint
values or free-text error messages are returned. Counts and EPS are
product-derived, not new metrics. These tools do not authorize repair,
deployment, or a product mount.

### Composed read host and local reviewed effect host (2026-12-16)

The existing optional SDK is now composed by two independent host
factories. The read host uses the same canonical issuer, existing
persistent client registry, BrowserConsent, grant store, verifier and
product read dispatcher; the browser lifecycle owns the only /authorize
route. It accepts only control.read, and registration is off unless
the existing registry's explicit authority is supplied and enabled.
The same actual product catalog and ProductAuthority must be used.
SDK DNS-rebinding protection remains enabled with the exact configured
Host and Origin, not an arbitrary header or wildcard. No product
JWT is accepted as an MCP grant and no mutation tools are registered.
The existing authenticated consent UI is still a deployment
integration requirement; the ASGI composition does not start a server,
mount itself in app.main, create grant tables or install policy.

LocalEffectHost is a separate, one-client, host-owned embedding of the
SDK read catalog and reviewed effect tools. The embedding host supplies
a current existing signed human request, independently authorized probe
routes and owned receiver bindings, and an out-of-band human approval
event. Each tool repeats the current product session and target RBAC
check. No read grant, product JWT or role override is supplied in tool
arguments. The host exposes a private exact-draft review view and
decision method; an instance-specific review ID plus fingerprint
prevents a delayed decision for a discarded review from approving a
replacement. No approval method is a tool. The model can only read
pending correlation/status (and the host-issued operation ID) and
consume the exact independently approved effect. Private prepared
configuration, source payload, credentials and internal proof digests
are not emitted. Host-owned review includes the independently approved
source and selected receiver targets, when applicable.

The reusable SDK registration now includes discovery review, numeric
cursor review/test, actual Runtime source review/test, test-delivery
review, pending review correlation and the existing topology,
processing, rollback, Run Now and Deploy operations. Positive typed
probe projections contain counts and status only. The local host has
a stdio entry method for an embedding application and no HTTP
listener, public effect route, grant scope or default approval
provider. A separately authorized external write transport and a
real user-facing host integration are not asserted.

Private wire qualification: actual SDK ClientSession over an isolated
loopback transport owned only by the test executed reviewed Connector
creation, catalog/readback, discovery, record selection, actual
exclusive numeric cursor proof, stopped topology, transform mapping,
destination enable, three independently observed synthetic UDP test
events, actual Runtime source probe, reviewed Deploy with the host
operation ID and committed receipt readback. After the host closed,
the existing Scheduler delivered 12 distinct events and persisted
cursor 12. Unauthorized pre-approval, stale review instance,
different login session, repeated execution and closed host were
rejected. No production network, authorization, or credential
changes. The composed read host was separately tested through actual
HTTP browser consent, code exchange and resource JSON-RPC with
control.read; wrong Host/Origin and disabled grants were rejected.
This establishes reusable host composition and isolated end-to-end
SDK qualification, not installed ChatGPT/Claude/Codex compatibility
or a publicly enabled Control product endpoint.


## Optional installed read-host candidate (WP-I)

The native product remains the only API, login, scheduler and asset service.
The optional service factory is `app.native_mcp.service:create_app` and is
selected explicitly instead of the ordinary `app.main:app` API entry point.
The normal product requirements/startup remain unchanged; install the pinned
`requirements-mcp.txt` extra alongside the existing native product
dependencies only when qualifying this optional service.

A native frontend build now emits both `index.html` and
`mcp-consent.html` with shared, same-origin Vite assets. The composed ASGI
application serves the latter only at the fixed `/consent` route. Existing
product login/MFA APIs, product assets and ordinary application routes remain
under the original product middleware. The existing SDK lifespan and the
product lifespan are each entered once. The read host exclusively owns its
fixed OAuth/SDK protocol paths; it has no generic proxy, registration route,
write scope, local effect tools or unauthenticated product API.

The launcher requires an explicitly selected operator configuration file
(`CONTROL_MCP_INSTALL_CONFIG`) with the following fields: `enabled` (true),
`issuer` (exact canonical origin), `code_lifetime`, `access_lifetime`,
`absolute_lifetime`, `browser_lifetime`, `browser_capacity`, and
`admission` (the existing AdmissionPolicy fields). All limits are explicit;
the candidate does not select production values. The launcher requires
existing product authentication enforced, legacy header trust off, the built
consent entry in the product frontend distribution, and the existing grant
schema columns present. Schema preflight is read-only; it neither creates
tables nor changes product permissions. Registration remains off. Existing
approved client records are required; this entry point does not enroll clients.

For an isolated, already provisioned native candidate the factory is usable
with Uvicorn's `--factory` mode. The listener, TLS/same-origin proxy routing,
service-manager integration, approved grant-schema provisioning/migration,
approved client enrollment, operational disable/restart procedure and external
client acceptance remain separate installation qualification gates. The
configured launcher enable state is fixed for its process lifetime; the
composition also supports an explicitly supplied live disable callback.
No production activation, public endpoint or remote effect scope is implied.


## Native installed listener and service-manager integration candidate

The actual loopback listener test exposed a static-asset failure that a
consent HTML-only test could not see: with REQUIRE_AUTH enabled, the
ordinary API middleware returns HTTP 401 for the consent page's JavaScript.
The installed read-host composition serves only the existing public build
distribution at root, favicon, assets and logo paths, including while its
MCP enable callback is false. Consent remains an exact protocol route.
StaticFiles rejects file traversal and escaping symlinks. Missing files
return 404, unsupported static methods return 405, and the original
product API middleware and role checks remain unchanged. This is not a
generic unauthenticated SPA fallback. Browser direct navigation to other
SPA routes still requires separate native installer UI qualification.

The optional native installer source artifact is
`packaging/native/mcp/datarelay-control-api.service.d/50-native-mcp.conf`.
It is a staged drop-in for the existing native API service, not an
additional listener or systemd service. Its ExecStart preserves the
native API unit's loopback binding, configured port and worker count,
and disabled Uvicorn proxy-header rewriting; only the factory entry
changes. The existing unit's pre/post-start checks, service account,
hardening, separate scheduler and restart policy remain in force.
It must not be copied into a running service configuration automatically.

The separate native installer lane must integrate the optional MCP
dependency into its existing hash-locked offline runtime bundle and
supply the approved schema and explicit installation configuration before
staging the drop-in. Disable/removal of the drop-in and API restart must
not affect the independently managed scheduler or erase existing grants.
The native nginx renderer currently forwards Host using `$host`, which
loses a non-default public port. The integrated native installer must
preserve the original canonical authority for MCP protocol requests
without broadening the exact issuer/Host/Origin checks; do not weaken
those checks or alter the frozen Docker proxy. TLS, real systemd
activation, restart/disable lifecycle and external-client acceptance
remain unqualified.

The listener scenario requires a candidate frontend build and disposable
test database. It exercises real Uvicorn TCP, existing product login,
consent code exchange, the official MCP SDK client, and revocation. It
does not execute Chromium or substitute for Browser/Full User E2E.

## Optional PostgreSQL schema v1 installation candidate

The installed read host uses the six existing grant, proof, client,
client-revocation, admission and browser-authorization tables. Their
initial DDL is frozen in `packaging/native/mcp/schema-v1.sql`; ordinary
product Alembic and product startup do not provision these tables.
The explicit schema module accepts a read-only `--check` or an operator
`--apply` with an expected `--catalog`. It verifies the actual catalog
and current single product Alembic head before proceeding. Installation
is transactional, serialized by a bounded PostgreSQL advisory lock, and
never repairs a partial schema. A matching existing schema preserves
all data, including revocations. No downgrade, client enrollment or
permission operation is included. Startup checks the six required tables,
column types/nullability, primary keys, indexes, check constraints and
proof-to-grant foreign key. The validated target is PostgreSQL 16.
Future structural evolution requires an explicit reviewed migration.

The optional native dependency overlay is maintained in
`requirements/mcp-native.lock.txt` under the separate existing native
packaging contract in `control-native-mcp-install-packaging.md`. The
integrated native bundle, TLS proxy, service activation and real client
acceptance remain separate qualification gates. Applying this schema to
a live catalog is not part of candidate development or qualification.

The isolated installed-listener test also runs four sequential TCP listener
lifecycles on the same authority: installed read host, ordinary product
entry point (MCP disabled), fresh installed read host (existing grant
works without new login or consent), and fresh installed read host
after revocation (old token rejected). Product REST remains available
while MCP is disabled; the schema is preserved. This is in-process
Uvicorn listener lifecycle evidence, not native systemd restart,
TLS reverse proxy, production or external-client qualification.
