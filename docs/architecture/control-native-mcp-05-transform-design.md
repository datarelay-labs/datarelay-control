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

## Saved disabled-route pipeline preview

The existing E2E draft preview already evaluates the saved native
pipeline in preview_only mode, but the runtime loader selected enabled
Routes only and the final formatting API rejected disabled Route or
Destination. An internal-only explicit selected Route ID now allows
the existing loader to supply a single saved Route, retaining its
actual disabled state, with dry_run true and persist_checkpoint false.
The shared formatter permits that same no-send preview mode only
through a server-side keyword; the public REST request schemas and
default runtime/REST gates are unchanged. No scheduler or sender is
called. Unsupported AI/other destination kinds are rejected.

The unmounted native MCP candidate requires a trusted caller with
product read authority and ownership of the caller-supplied JSON.
A fresh PostgreSQL REPEATABLE READ READ ONLY transaction binds current
saved Connector/Source and Stream/Route/Destination identities and
timestamps, associations, stopped Stream and disabled Route. A saved
Mapping row is required so extraction follows the actual runner paths,
not a caller override or guessed draft fallback. Existing sample
structural bounds apply (128 KiB, 4000 nodes, depth 12); at most 10
events are evaluated. The current product preview captures its masked
display projection, not a guarantee of secret detection or identical
unredacted wire bytes. A policy-allowed preview is not authorization
to send; actual activation flags and explicit no-effect evidence are
retained. Existing tokenization persistence-required response is
preserved; preview cannot create tokens or quarantine records.

One coherent read snapshot is not a durable approval or apply token;
transform and governance row revisions can change after preview.
Aggregate admission, wall-clock CPU bounds for advanced stored
expressions, public output/sample ownership, broader runtime stages
(e.g. source fetch, schema drift, replay/dedup and dynamic/failover)
and client acceptance remain open. No new privilege or public tool.

Qualification: 4/4 private PostgreSQL tests exit 0. Actual inherited
Protection (mask), Classification (CONFIDENTIAL), Policy (audit) versus
Route override Protection (drop), Classification (RESTRICTED), Policy
(quarantine). Allowed policy produced a formatted preview; quarantined
policy produced no outbound preview messages. Both Routes/Destinations
remained disabled, no delivery, token, quarantine, journal or checkpoint
change; tokenization failed closed. Reference, sample limits, and
existing runtime selection tested. Three selected existing REST
regressions exit 0, including enabled saved pipeline and disabled
formatter rejection. Private PostgreSQL shutdown verified. Fixture
rules and sample are synthetic; no production or external client test.

## Global and Route governance rule creation candidate

The initial create-only profile uses the existing product Wizard
direct protection configuration service for a new Global rule (without
a finding), and the existing Global/Route classification, policy and
Route protection creation workflows. It does not fabricate, acknowledge
or resolve runtime sensitive findings, edit existing rule bundles or
change authorization. Existing rule rows, including finding-derived or
disabled rules, are preserved. Existing governance workspace overrides
remain inputs to the product resolvers, not replaced by this candidate.

A strict typed draft binds current Connector/Source, Stream, complete
direct Route inventory, actual Global/Route transform row references,
and complete rule ID/timestamp inventories (including disabled rows
and explicitly empty sets). Stopped/disabled topology is required.
Maximum 16 direct Routes, 64 existing rows per rule family per scope,
64 total new rules, basic member protection paths. All requested new
rules are enabled configuration on the disabled topology; no runtime
start. These are provisional internal authoring restrictions. Creating
the first Route rule bundle can replace the inherited Global rule
bundle for that family, so the draft must explicitly identify every
affected family, including Global rules created in the same request.
This acknowledgement is only a plan precondition, not approval.

The read-only planner returns counts and inherited replacement impact.
Persistence uses the existing shared product transaction pattern, locks
the parent rows, all bounded Route and transform/rule rows, rechecks
the inventory and local runtime owner, creates rules through product
schemas/services, reads effective status/counts through existing
product read services, records a product audit event, commits once,
and returns created rule IDs and timestamps. Any unexpectedly existing
Global direct-upsert outcome aborts rather than overwriting. No new
table, rules engine or public write grant. No universal serialization
against noncooperating legacy writers, distributed runtime exclusion,
rule edit/delete/rollback, complete configuration-version coverage,
durable idempotency or public approval contract is claimed.

Qualification: 6/6 private PostgreSQL tests exit 0 across groups.
Six Global/Route rules created in one transaction; product effective
readback differentiates inherited/overridden families and actual
saved-route native preview confirms classification and quarantine
decisions on synthetic data. Existing checkpoint retained. Failure
after last Route policy create rolls back every rule and journal;
stale inventories, existing rule bundle replacement, missing explicit
inheritance replacement acknowledgement, missing transform or Route
references and competing empty-set requests verified. Test principal
and samples are fixtures only. No delivery, live runtime, production,
public authorization or browser/client acceptance.

## Explicit unmapped-field handling and one-Stream migration

The native MCP transform draft now exposes the existing product
unmapped_fields_policy through global_unmapped_fields_policy and
MappingOverride.unmapped_fields_policy (pass_through or drop_unmapped).
There is no new engine, schema, formatter or runtime path. Only the
existing policy meta key is accepted alongside basic JSONPath mappings;
other advanced metadata still requires its own supported authoring
contract. The caller cannot smuggle metadata into a field mapping.
Omitting the policy preserves the stored explicit value; creating a
replacement without a prior Route mapping preserves the effective
Global policy (including a same-draft Global change). Policy-only
Global edits preserve the mapping fields. A zero-field raw mapping
requires explicit pass_through in the Global profile, and deployment
recognizes the explicit persisted pass-through marker rather than
mistaking it for a mapped output. A zero-field drop_unmapped and
an inherit override containing replacement fields or policy are rejected.
Accidental empty mappings remain blocked by deployment preflight.
Existing revision checks and product save/resolve stages remain in use.
Native effective transform receipts report policy and count actual
mapping fields, not metadata; preflight identifies explicit raw mapping.
Raw mapping does not bypass existing enrichment, protection,
classification, policy or formatting.

Private signed-login SDK integration on 2026-12-16 KST reused the
original stopped Stream and Raw Route while adding a second Normalized
Route (no duplicate collector). Original Route and Global transform
references were unchanged during sibling authoring. The Raw Route
preserved every source field/value; the Normalized Route retained three
mapped fields, removed unmapped content and applied the existing
route-specific full-mask protection. Both retained the existing
CONFIDENTIAL classification stamp. Two independently observed
3-event Test Sends preceded reviewed deployment. After the host closed,
one real Scheduler invocation fetched one 12-event batch and delivered
12/12 events to each private UDP receiver. One Checkpoint was committed.
Actual received Syslog message bytes: Raw 7086, normalized 1518
(78.58% lower for this synthetic batch, excluding transport overhead).
This is not a customer cost or vendor-specific SIEM ingestion claim.
The fixture's initial comparison expected no additional classification
field; corrected the assertion to require the existing classification
metadata and exact source values rather than disabling classification.
The earlier model-field omission was fixed before final regression.
No production settings, customer collectors, credential changes,
external egress permissions or other product repositories changed.
