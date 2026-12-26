# MCP-04 — Stream, Destination and Route topology planning

Status: internal candidate; not public MCP write support.
Authority: Native MCP Charter, Product Charter, Stream Wizard and
Route Processing UX. One Stream is the collection/execution unit; each
Destination gets its own Route. No parallel engine or configuration store.

## Goal, supported inputs and non-goals

A typed topology draft selects an existing Stream with its current
revision or creates one disabled HTTP polling Stream from current bound
Discovery evidence. All Routes reference the same Stream. Explicit
Destination reuse requires its current revision; new Destination choices
initially support SYSLOG_UDP/TCP/TLS and credential-free HTTPS Webhook.
TLS creation fixes strict verification. Existing saved Destinations are
selected by identifier/revision, not by copying their credentials. Every
Route requires its own explicit failure policy. New Destinations and
Routes are disabled, and a new Stream is STOPPED and disabled. No
automatic enablement, start, update of an existing Stream/Route/Destination,
credential provisioning, connectivity test or delivery.

The restricted candidate requires an explicit integer polling interval
(1–86400 seconds), up to 16 requested Routes, and complete discovery
field counts and a sample target of at least 10 records for a new Stream.
These are provisional authoring bounds, not global scheduler limits.
Union Schema uses the existing Wizard persistence shape, without sample
values. The optional checkpoint choice is checked with the existing
Discovery planner, then held until real vendor incremental semantics
are tested. No unverified checkpoint becomes persisted configuration.

## Product validation and dependency boundary

Use StreamCreate, DestinationCreate and RouteCreate plus the existing
Destination configuration validator. The planner reads only necessary
identifiers, revisions and endpoint projections with no autoflush. It
does not call mutation, HTTP or runner services. Reject stale/missing or
cross-source Stream references, stale/missing Destination references,
duplicate requested Destination IDs, duplicate new Destination names,
and already linked Stream/Destination pairs. Reject an observed existing
same-Source same-endpoint Stream (including legacy endpoint_path and
trailing-slash spelling), irrespective of enabled state or HTTP verb;
require explicit reuse rather than adding a second collector. Distinct
well-formed paths can be planned; conflicting/unsupported legacy paths
or an inventory above 256 Streams require review.

This is bounded observed-state validation, not cross-Connector semantic
deduplication, a lock, transaction reservation, idempotency key or
concurrency guarantee. No new schema/migration. Actual apply must
revalidate dependencies and serialize conflicting effects using the
existing product mutation/audit/version boundary. Existing REST create
handlers commit independently; a future authorized apply must design
atomicity/recovery, not silently use a sequence of partial commits.
Internal prepared payloads are not public results or executable tokens;
names/paths/addresses remain customer data. No public tool or role/grant
change; external write scope and trusted per-call authority remain open.

## Qualification

- Final isolated SQL planner tests 22/22, exit 0.
- Final isolated PostgreSQL product integration 2/2, exit 0, private
  Unix-socket PostgreSQL with fixture-only catalog and teardown verified.
  The actual product REST create/get handlers persisted one Stream and
  two Routes, retained the reused Destination, recorded four existing
  product configuration versions, preserved schedule, excluded the new
  disabled Stream from scheduler eligibility and left checkpoint absent.
  An existing running Stream fixture retained its original enabled Route,
  schedule and scheduler eligibility while adding a disabled Route
  without a second Stream. Discovery inputs were synthetic; no delivery,
  external source call or live running worker was executed.
- Earlier broader product REST regression log: 32 passed (including the
  two new integration tests), but managed-host tool timed out at 30s and
  shell exit receipt was unavailable. The pytest process finished and
  the private PostgreSQL fixture was explicitly stopped and verified.
  Do not conflate that historical log with the exact final focused
  exit-zero receipt.
- API readback is not actual browser UI or external MCP client E2E.

## Shared product transaction candidate

The previous independent REST commit limitation is resolved for the
internal disabled-topology candidate. Existing REST create handlers
delegate to the same transaction-neutral product staging functions
in streams/service, destinations/service and routes/service. Product
validation, audit and configuration-version snapshot logic is shared;
REST handlers still own their individual commits and response schemas.
The existing destination normalized-name uniqueness check now uses a
PostgreSQL transaction advisory lock, shared by create and rename.

The unmounted topology transaction takes an explicit product session
factory and audit Request from a trusted caller. In one new PostgreSQL
transaction it revalidates typed input, locks Connector and Source,
existing Stream or bounded same-source Stream set, existing Destination
IDs and sorted new Destination names, and prepares the plan again. The
bounded same-source row locks protect against concurrent endpoint edits;
parent locks also serialize relevant FK inserts. Existing unique route
constraint remains the backstop. Local lock timeout is five seconds;
statement timeout is fifteen seconds. Use the shared product staging
functions, reject any unexpected activation, commit once, and return
IDs/revisions only after successful commit. Journal writes participate
in the transaction. No direct configuration insert outside the shared
services, new tables, or separate configuration engine.

This does not change authentication or grant policy. The internal
transaction is not a public dispatch method; current caller authority
and explicit exact-draft approval must be established before any future
mount. No globally enforced deduplication of arbitrary REST or legacy
writes, cross-Connector semantic deduplication, existing config update
workflow, durable idempotency receipt, automatic retry or unknown-commit
recovery is claimed. A commit communication error is reported as
unconfirmed, not successful. No Stream/Route activation or checkpoint
mutation is performed. The shared name lock changes concurrent create/
rename coordination without changing the existing name-validation rule.

Qualification:
- Private PostgreSQL tests: five non-concurrent cases exit 0 (atomic
  save and REST readback, failure after last route and journal rolls
  back all seven entity/journal counts, stale Source/Destination, reuse
  existing Stream). Three concurrency cases after final lock refinement
  exit 0 (duplicate collection attempts, normalized Destination names,
  concurrent existing Endpoint edit). The non-concurrent set predates
  the final bounded existing-Stream lock refinement; final CI is required.
- Existing product REST Stream and topology integration 4/4 exit 0;
  selected Destination REST validation 4/4 exit 0. Route CRUD pytest
  log 10/10 passed; managed host call reached its 30s timeout and no
  shell exit receipt was retained. Verified process ended and stopped
  its exact private PostgreSQL instance. No production service touched.
- All successful private runners verified shutdown. Test principal and
  Discovery sample were fixture-only; no external MCP authorization,
  actual browser or delivery acceptance.

## Existing disabled configuration update candidate

Existing REST PUT handlers now delegate to transaction-neutral product
update stages as well as the previously shared create stages. Their
optimistic concurrency preconditions, product validation, audit,
configuration versions, masked-secret preservation and route conflict
responses remain in use. The route conflict regression patches the
same duplicate lookup at its new shared service location; assertions
and simulated race are unchanged.

The unmounted topology_update service exposes a restricted typed draft
and read-only plan, then revalidates the original draft inside one
PostgreSQL transaction under Connector, Source, Stream, Destination,
Route and sorted destination-name locks. It uses the existing product
update schemas and stages; only changed fields are submitted. The
initial editable profile is Stream name/polling interval, Route
name/failure policy, and exclusive disabled Destination name. Stream
must be STOPPED and disabled; modified Routes must be DISABLED and
disabled. Destination rename also requires disabled state, exclusive
direct Route association and absence of dynamic/failover references.
Reject stale revisions, mismatched associations, unexpected fields,
duplicates, active objects, no-op drafts, and a detected local runtime
owner. These are provisional internal authoring restrictions, not
changes to existing product REST capabilities.

No source, endpoint, target address, credential, routing relationship,
activation, checkpoint or other arbitrary config change is authorized
by this profile. No runtime operation or public MCP grant is installed.
The local runtime owner check is not distributed execution exclusion
or production/live-worker acceptance. Trusted caller authority and
exact draft approval, durable idempotency/unknown-commit reconciliation,
broader configuration editing, and final client/UI E2E remain open.

Qualification: 12/12 private PostgreSQL tests on final code with
exit-zero receipts across focused groups. Initial core group printed
3/3 passed but hit the managed tool 30-second limit; the exact isolated
database was stopped and the three cases rerun in two smaller groups
with exit 0. Confirmed read-only preparation, real product REST GET
readback, three updated product journal/version entries, unchanged
checkpoint value and revision, unchanged endpoint and masked
destination configuration, late failure rollback, stale/active/shared
rejection, identical revision concurrent single commit, strict schema
and no-op rejection. Runtime-owner rejection uses injected test state.
Six selected existing Stream/Route/Destination REST regressions passed
with exit 0, including the simulated unique-constraint race. Private
test instances were shut down; no production service or live data
access, browser/client E2E or external connection.
