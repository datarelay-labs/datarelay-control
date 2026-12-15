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
