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
