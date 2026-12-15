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
