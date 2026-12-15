# MCP-05 — Global / Route transform authoring

Status: internal candidate, not public MCP configuration authority.
Authority: Native MCP Charter, Product Charter and Route Processing UX.
One Stream supplies the shared extraction; each Route resolves its own
effective mapping and enrichment using the current product resolver.

## Initial supported authoring profile

Use the existing Global Mapping UI bundle and Route mapping/enrichment
schemas. This first profile accepts basic event-relative dot-member
mapping (up to 64 fields) and static scalar enrichment (up to 64 fields,
512-character strings and finite interoperable numbers). Explicit
replacement, inheritance and empty Route mapping are distinct. Global
mapping is nonempty. Existing advanced mapping/enrichment or disabled
enrichment is not replaced through the basic profile. No arbitrary
JSONata/regex, computed rule, credential, governance rule or execution
state edits. Preserve existing extraction paths and raw payload mode;
new route mapping inherits the previous Global raw payload mode if
present. No-op requests are rejected. Authoring bounds are provisional,
not new product-wide restrictions.

All direct Routes of the Stream are inventoried, including unchanged
siblings (maximum 16 in this candidate). Stream must be STOPPED and
disabled and all inventoried Routes DISABLED and disabled. Bind saved
Connector/Source, Stream and Route revisions and actual Global/Route
Mapping and Enrichment row IDs plus updated_at; an absent row is an
explicit null reference. No read-only grant is a mutation authority.

## Shared persistence and readback

The existing product Global bundle and Route saves delegate to
transaction-neutral stages; legacy wrappers retain their single commit.
The internal planner validates the exact draft without writes or network.
The persistence candidate takes an explicit session factory and trusted
audit Request, locks Connector/Source/Stream then bounded Route and
transform rows, validates all references again, invokes shared stages,
records a product audit event, and commits once. Existing product
Global mapping configuration-version logging is preserved. Explicit
inherit uses the existing product clear-override behavior. Return
post-commit row revisions (including absence), effective mapping and
enrichment sources/counts and processing status via the existing
build_route_transform_effective / runtime resolver. No raw data or
configuration values in the receipt. No new tables or duplicate engine.

The transaction serializes cooperating requests and locks existing rows;
it is not universal stale-write protection for legacy writers without
revision checks. Local runtime-owner check is not distributed worker
exclusion. Exact-draft approval, public mutation grant, durable
idempotency/reconciliation, complete advanced configuration and
configuration-version/rollback coverage for all transform entities are
not implemented. The existing product save path retains its optional
readiness hooks; the missing governance_snapshot module in this checkout
is not treated as governance proof. Existing product raw/advanced
behavior and disabled-enrichment resolver semantics are not changed.

## Qualification

- 9/9 final private PostgreSQL tests, exit 0 across focused groups.
  Read-only preparation; atomic Global/Route save; actual product REST
  effective GET readback; the existing route transform stage and native
  dataplane transform the same fixture record into distinct inherited
  and overridden payloads. Original event and persisted checkpoint
  preserved. Late-stage failure rolls back all transform and journal
  writes. Empty override vs inheritance, concurrent absent-row
  references, stale Global/Route actual row revisions, no-op rejection,
  complete Route inventory, advanced config and invalid path checks.
- Existing product REST save regressions: Global bundle 3/3 and Route
  mapping/enrichment save/empty/inherit 4/4, exit 0.
- Private test catalog shutdown verified after each group. No actual
  external source, destination, live worker or browser/client E2E.
  Transform-stage payload differentiation is not a full policy or
  delivery preview. Protection/classification/policy effective proof
  and safe non-delivering complete pipeline preview remain next.
