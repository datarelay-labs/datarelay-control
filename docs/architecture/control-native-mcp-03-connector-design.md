# MCP-03 — Declarative Connector planning

Status: isolated candidate; no new tool mount, credential authority or
mutation permission. Source of truth: native MCP charter and roadmap #354.
WP-A remains partial (browser acceptance and actual activation open).

The current Connector REST handlers own normalization, validation, audit,
compound Connector/primary Source persistence and optimistic concurrency.
ConnectorService and SourceService are placeholders. Direct SourceCreate
accepts arbitrary config/auth maps; do not expose them as agent authoring.
Use the existing Connector creation configuration builder as the shared
pure contract, not an independent configuration engine.

Initial supported authoring slice: generic HTTP polling, no_auth,
explicit HTTPS or HTTP base URL accepted by product host validation,
TLS verification on, no arbitrary headers/proxy/auth fields, STOPPED
connector, no scheduled auth checks. This is a provisional restricted
MCP input profile, not a restriction on existing REST or a new egress
policy. No network request, database write, runtime activation, or
credential retrieval by this planner. Product normalization is shared;
the preview returns no arbitrary user values or executable payload.

Existing saved connector identity is the intended reference for
server-side credentials; no portable secret handle, cross-connector
credential copying, or new secret store is implied. Existing
ConnectorAuthTestRequest and HttpApiTestRequest can load source
configuration by connector_id. The draft overlay has destination
binding checks. Future probe integration must reuse actual existing
services, retain egress and role checks, ensure read-only/bounded
requests and safe outputs, and must not trust arbitrary URLs or maps.
Do not claim this slice completes authenticated connector creation,
sample discovery, pagination/checkpoint selection, revision-safe
mutation or actual receiver acceptance. Write scope and audit
integration require review before activation; existing control.read
grant cannot mutate.

## Qualification

The candidate extracts the existing primary-source construction into
build_connector_source_for_create and reuses it in the existing REST
create path and the unmounted HTTP connector planner. Existing REST
transaction, audit, defaults and response behavior are retained. The
planner's result is deliberately not a persistence or execution request.
23/23 isolated planner tests passed. Combined actual PostgreSQL regression
84/84 passed (including those 23 cases) for existing generic HTTP CRUD,
database-query connector configuration, connector/destination input
validation and planner contracts. Evidence connector-plan-regression.V8FjF8;
exit 0; private PostgreSQL stopped. Existing Starlette deprecation warnings
do not change the result. Actual saved-connector reference binding and
network discovery remain separate unimplemented gates.

## Saved Connector reference and discovery request preparation

The initial isolated reference supports exactly one owned HTTP polling Source.
The Connector REST loader prefers HTTP rows, whereas the preview service
loads the lowest Source ID. Multiple Source rows are therefore ambiguous
for this first slice; do not silently select either row. Other product paths
retain their existing behavior. References contain Connector ID, Source ID,
type, and both existing updated_at revisions; they are not grants, secrets,
or portable credentials. A single positive SQL metadata query reads no
configuration or authentication columns. Both revisions and ownership are
rechecked before internal request preparation.

The restricted discovery draft accepts only GET and a bounded relative path
without URL, query, fragment, traversal, or override maps. It constructs the
existing ConnectorAuthTestRequest and HttpApiTestRequest using the saved
connector_id, no inline source or checkpoint. This preparation is deliberately
unmounted and non-executing: the existing product authority must be checked
and the same source/revision bound at execution, not merely at preparation.
Actual probe authorization, target and egress controls, bounded response
processing and safe sample/discovery output remain required. A read grant
does not authorize a network probe. No migration, credential change, or
runtime or product route change.

Qualification: 35 isolated SQL/request contract tests passed, including
actual metadata query inspection, stale Connector and Source revisions,
cross-Connector Source mismatch, unsupported/ambiguous Sources, strict
endpoint and override rejection, and no execution/secret copying.

## Execution-time Source snapshot binding

The shared product connector module now reads the owned HTTP Source,
both revision tokens and its internal configuration in one SQL statement.
Metadata-only reference reads still omit configuration/auth columns.
Both existing preview service entry points accept an optional internal
expected_source_reference; stale, missing, cross-connector, unsupported
or ambiguous references fail with a fixed 409 before HTTP transport.
The bound branch shares the restricted GET/path grammar and refuses
inline source, absolute URL, headers, query/body or checkpoint overrides
even if a prepared request was changed. The existing unbound REST
paths and public request schemas are unchanged.

This is configuration snapshot consistency at the point of loading,
not a lock across external I/O or a new access grant. The trusted caller
must still establish current identity, authorized probe scope, target
and egress restrictions and bounded transport/response handling before
any MCP dispatch can execute a real request. Existing product preview
output is not a safe MCP response contract; it may contain customer data.
No endpoint or live probe is enabled by this change.

Qualification: combined isolated SQL metadata/request binding,
actual existing preview/auth functions with simulated HTTP transport,
and legacy API/auth/secret-echo/draft-overlay regression: 205/205 PASS.
The simulated transport verified exact target and fixture authentication,
response array discovery and no fixture-secret echo; stale references
and invalid request shapes never reached transport. No real vendor or
customer endpoint was contacted.

## Bounded discovery and explicit record selection

Reuse the product response-analysis heuristics and Rust runtime extraction,
schema path inventory, and per-event occurrence counting. The first
candidate slice supports explicit dot-delimited object-member record array
and event-root paths. Indexed, wildcard, ambiguous literal-dot or mixed
record arrays are not implicitly selected. Checkpoint and pagination
candidates are descriptive only; keep response envelope and event-relative
scope distinct. Do not infer the vendor's request parameter or pagination
algorithm from a response field alone.

An internal projection accepts a successful complete product HTTP API Test
result. Its parsed input is bounded to 128 KiB, 4000 nodes and depth 12
before discovery processing. A selected sample covers at most 20 records;
10 is the minimum sample target, not an assertion that smaller samples
are complete. Rust schema inventory is capped at 256 fields, with
occurrence counts and explicit incomplete-count warnings. Rare flags are
unknown when counting is incomplete. Candidate lists and serialized output
are bounded (24 candidates per list, 64 KiB output). No raw sample values,
URLs, headers or arbitrary diagnostics are projected. Field paths remain
customer data, and require authorized disclosure; metadata projection is
not a secret detector or permission decision. It is not a transport byte
limit, durable sample identity or authority to execute a request. No
automatic selection, config write, checkpoint update or delivery occurs.

The existing authenticated request executor currently buffers the HTTP
response before preview truncation and uses environment proxy settings.
An approved bounded transport/egress and per-call probe authority must be
integrated before any external MCP execution is mounted; do not promote
the existing read grant. Actual vendor pagination request construction,
checkpoint confirmation, and durable sample binding remain open.

Qualification: 96/96 combined discovery, existing response analysis and
reference regression passed. Additional real loopback HTTP fixture passed
(1/1): saved Connector revision, fixture bearer auth test and API Test,
20-record selection, accurate schema counts, cursor candidate without
cursor value, no persistence/delivery/checkpoint and worker shutdown.
No production or external vendor endpoint contacted. No public MCP or
OAuth/role configuration change.

## Bounded transport integrated with existing API Test

The internal HTTP preview entry point now accepts a trusted approved-route
object only alongside its current saved Connector/Source reference. The
existing authenticated request executor uses a single-request bounded
client for this branch; legacy REST and standalone auth test behavior
remain unchanged. The trusted egress decision supplies an exact canonical
URL and pinned numeric address. The route object itself is not authority,
a public input schema, an allowlist, or an alternative to current product
role/grant checks. No public tool or production egress resolver is mounted.

The first supported slice is GET with no body/query override; no-auth,
Basic, Bearer and header API key use existing auth execution. Token exchange,
session login, query API keys, ambient/explicit proxies and disabled TLS
verification are not supported by this slice. TLS validates the original
hostname and connects to the pinned address; cleartext HTTP is limited
to a literal loopback fixture. Authorized private HTTPS targets remain
a future product egress-policy decision. Exact URL and header checks
prevent request overrides. No redirect, retry, or secondary HTTP request.

An async streamed read enforces a 64 KiB raw body limit and 10-second
total I/O deadline (or lower trusted limits), including slow body trickles.
Compression is rejected rather than decompressed without a budget.
Successful JSON is checked for duplicate keys, finite values, UTF-8,
node/depth/size limits before existing auth/preview analysis. The
structural validator is shared with the discovery projection. Error
responses are bounded, and bound-path transport failures return a fixed
error. This is not a new persistent sample store, grant scope, or complete
egress policy; aggregate admission/concurrency, production trust settings
and authorized probe dispatcher remain separate integration gates.

Qualification: 276/276 affected local tests passed, including real
loopback HTTP saved-reference-to-discovery, real TLS handshake/SNI with
trusted matching certificate, wrong hostname/untrusted certificate
rejection, request overrides, redirects, compression, oversized declared
and streamed bodies, deadline under slow trickle, structural budgets and
legacy auth/API/secret echo/draft overlay/response-analysis regression.
TLS fixture uses a test-owned CA/certificate context; production trust
settings were not changed. No production/external target or external MCP
client acceptance. No production schema, auth policy or permission change.

## Transient revision-bound discovery and checkpoint planning

The internal one-sample execution path calls the bounded product API Test
once with the saved reference and trusted route. Recheck the reference
after I/O and before and after each projection. A sample is owned by its
server execution context and expires after 120 seconds. It is not a
client token, durable cache or a new permission. No global sample store
is added. Current actor/grant, sample ownership across public calls, and
trusted egress still need a separately authorized dispatch integration.

Checkpoint planning requires an explicit event-relative discovered field,
request parameter and declared vendor ordering semantics. The initial
supported cases are unique nonnegative integral cursors (within exact
JSON integer range) or unique uniform UTC ISO timestamps. Missing,
duplicate, incomparable and opaque values are not promoted. Envelope
cursor candidates cannot be mapped into the product's current event-based
incremental framework. The existing incremental config normalizer/parser
and shared API Test/runtime HTTP request builder validate the chosen
strategy and identical parameter template substitution with a synthetic
checkpoint. This verifies configuration compatibility only, not actual
vendor ordering, cursor lifecycle or second-page retrieval. The plan
contains no sample/checkpoint values and is non-executable; no Stream
config or checkpoint is changed.

Qualification: focused tests 13/13 passed (including real HTTP loopback
with one bounded request, expiry, stale source, changes during I/O,
candidate validation and template parity). Initial isolated test attempted
an ORM lookup requiring unrelated model registration; corrected fixture
to update its own isolated table directly and verified the intended
revision change. No production or external vendor requests.
