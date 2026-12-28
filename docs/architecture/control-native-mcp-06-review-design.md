# MCP-06 — internal dry-run review and configuration apply

Status: internal candidate, not public MCP mutation authority.
Authority: Control Native MCP Charter; existing product configuration
transactions and revision contracts. No separate configuration engine,
database ledger, public endpoint, authorization or deployment change.

## Review contract

The shared configuration_review module uses a fresh PostgreSQL
REPEATABLE READ READ ONLY transaction and the existing four typed
planners (new disabled topology, existing restricted topology update,
basic transform, initial governance creation). No writes or network
calls occur during review. A topology creation may consume existing
bound discovery evidence, not fetch another sample. Actual scalar
before/after field values are projected for supported topology updates.
The other three review types expose structural create/reuse,
replace/inherit or rule creation and inherited replacement impacts.
Their exact typed draft and prepared configuration are also retained
internally as canonical JSON bytes. Structural impacts are not a
complete field-by-field effective configuration diff.

The immutable process-local review retains the original trusted session
factory object and audit caller identity/role, operation, canonical
draft, prepared payload and impact. The SHA-256 fingerprint is only
internal correlation, not a signature, secret, approval, access token
or persisted idempotency key. Canonical components and combined
fingerprint input are limited to 512 KiB; oversized input is rejected.
No raw credentials, source data, public serialization or new authority
is introduced; customer names and enrichment values can still be
sensitive and the internal review must not be logged or returned as a
public response. Factory identity assumes the trusted caller keeps its
binding fixed. Audit identity is not independently authenticated here.

## Reviewed apply

New explicit reviewed wrappers require a retained review object.
Existing private mutation stages remain reusable by trusted product
callers. After the existing ordered locks, revision/association checks,
and plan recomputation, compare the exact operation, actor, factory
context, draft bytes, prepared bytes, impact bytes and fingerprint
before the first write. Reject mismatches, including a changed
discovery projection with an unchanged typed draft or a changed
selected before-value without a revision advance. The four existing
product transaction paths commit only once and return the existing
post-commit entity/revision receipt plus review fingerprint. No
automatic retry, start, send, checkpoint advance or public mount.

A future authorized public caller must establish current product
identity, exact human approval and mutation authority independently
and must not accept serialized review objects from clients. The
review is process-local, not durable approval or an unknown-commit
recovery mechanism. Revisions do not universally detect unrelated
legacy writes which fail to advance revision. Existing rules, sampled
values and other nonprojected dependencies are not a comprehensive
configuration fingerprint. Full desired/actual diff, proposed-config
pipeline validation, readiness checks, bounded send, deploy/run-now,
durable idempotency, exact approval persistence, rollback and actual
client E2E remain open.

## Qualification

14/14 private PostgreSQL tests passed with exit 0 across focused
groups: actual five-field topology diff, no write before apply,
post-commit receipt, unchanged checkpoint, changed actor/factory/
draft/diff/fingerprint or missing review, stale revision, same-revision
before-value change, competing reviewed updates single commit,
reviewed create/transform/governance with changed draft rejection and
successful exact apply, and changed discovery projection rejection.
The topology-update group of ten ran before the addition of the other
three wrappers; final exact-HEAD CI remains required. All private
PostgreSQL instances were shut down. Fixture identities and synthetic
samples do not prove public authorization or live delivery.

## Saved configuration deployment preflight

The existing Wizard distinguishes connector/request readiness, current
sample test, record and sync-position confirmation, mapping, protection,
and delivery readiness. The existing runtime start service changes
Stream execution state and does not independently establish all of
those conditions. The new unmounted deployment_preflight candidate
provides read-only configuration evidence, not a replacement Wizard
gate or a start command.

Require exact saved HTTP Connector/Source and Stream revision,
complete bounded direct Route inventory including unselected siblings,
explicit selected Routes, Destination associations and revisions,
actual Global/Route transform row revisions and complete rule
inventories. Read the current configuration in one PostgreSQL
repeatable-read read-only transaction. Reuse the existing Destination
configuration validator, effective transform/protection/classification/
policy reads, and local runtime-owner predicate. This initial profile
requires a stopped disabled Stream, disabled Route inventory, enabled
Source, supported GET relative endpoint, valid polling interval,
saved Mapping and nonempty effective mapped output for selected
Routes. Dynamic/failover configurations require separate review.
Destination enabled state is reported independently of configuration
validity; no implicit enablement is performed. These are provisional
internal checks, not product-wide restrictions.

Even when all configuration checks pass, deployment_ready remains
false. Current source test, record/sync binding, exact pipeline
evidence, receiver receipt and explicit deployment approval are
unverified. This is not a future authorization token, universal
readiness evaluation, distributed runtime exclusion or live
configuration fingerprint. No source probe, send, mutation,
checkpoint update, activation or new public authority occurs.

Qualification: 5/5 private PostgreSQL tests exit 0 in two groups.
Checked successful configuration with deployment not authorized,
actual inherited/overridden processing statuses, unchanged catalog
and Stream state, incomplete inventory, stale rule revision, invalid
selected Destination, enabled unselected sibling, local owner
predicate and explicit selection. Local owner state was injected.
Private PostgreSQL shutdown verified. No network send or live-worker
test.

Bounded test delivery remains unqualified: a separately drafted
internal fixture-only candidate was not included in this commit.
The managed-host request to create and execute actual loopback
receiver tests was rejected by platform safety checks; test file
absence was confirmed. Do not count a send/receiver receipt or
attempt an alternate path around that restriction.

## Existing sample and saved pipeline deployment evidence

The new unmounted deployment_evidence candidate evaluates an existing
BoundDiscoverySample in the same read-only PostgreSQL snapshot as the
saved configuration preflight. No new source request is made. The
trusted caller must already own the internal sample; it is not a
public token. Copy the bounded product response within that invocation
without refreshing its expiration. Match saved Connector/Source
revisions and exact endpoint, reject additional request settings
outside the initial GET/no-pagination profile, and preserve the
actual Mapping extraction paths. Require at least ten observed
records and complete field-count evidence; compare the actual native
extractor with explicit full-sample record selection. Reject
inconsistent stored record paths. This is observed evidence, not
proof of runtime request/auth parity or future source availability.

Reuse the existing product pipeline and formatter for selected
disabled Routes only, up to ten events per Route. Basic mapping and
static enrichment profile checks apply. Compare actual saved route,
stream and destination identity and evaluated record counts. Return
counts, policy permission, formatted message count and warning
status, never sample values or formatted payloads. A quarantined
sample with no outbound preview is a valid pipeline evaluation, not
evidence of a working destination. Configuration preflight and
pipeline evidence are still not deploy authorization or an exact
future configuration guarantee. Runtime source request, sync
position, receiver proof and explicit approval remain unverified.
No actual activation, delivery or checkpoint mutation. Existing
advanced governance/runtime CPU limits, aggregate admission and
durable evidence ownership remain open.

Qualification: 8/8 private PostgreSQL tests exit 0 in three groups.
Existing synthetic bound sample of 12 records, ten per selected
Route, inherited allow vs overridden quarantine through actual
native preview, skipped unselected Route, no source re-fetch or
catalog/checkpoint change; expired/short/wrong-endpoint sample, stale
rule revision, request override and record path mismatch rejected.
No external source test or receiver proof is claimed by this evidence.
All private PostgreSQL instances shut down.

## Owned fixture synthetic test delivery

The earlier managed-host safety denial was retried once on the same
tool, host and exact isolated receiver-test request on the next
continuation. This time the platform allowed it; no alternate
execution path or restriction bypass was used. The previously
untracked candidate and its tests are now qualified and committed.

This internal, unmounted candidate reuses the existing
run_bounded_destination_test_delivery and product adapters. The
trusted test caller must own a literal loopback TCP or UDP receiver
and approve that exact effect. Restrict to an already enabled saved
Destination matching the receiver type and port, exact simple
127.0.0.1 config, no other config keys, credentials or rate limits,
timeout 0.1–2 seconds, port 1024–65535, and 1–10 product-generated
synthetic events. These are fixture restrictions, not production
egress rules. No caller payload, arbitrary target, implicit enablement,
DNS or external network delivery. The read-only review binds the
same trusted factory and actor, exact typed draft, saved target and
config, count and impact. Under a locked Destination row, recompute
the review before reserving a single in-process attempt. Existing
product audit records distinguish adapter completion and uncertain
send failure; an audit or commit error after a possible send is
unconfirmed, never automatically retried.

The receipt contains logical count, attempt ID, review fingerprint,
adapter status and product test-delivery ID, with receiver_confirmed
false. TCP socket completion and UDP send are not receiver ingestion
attestations. Separate test-owned receiver evidence verifies actual
messages. Process-local reservation is not durable idempotency,
restart recovery, aggregate admission, wall-clock deadline, public
egress authorization or independent receiver attestation. The
existing product public test-delivery API and sender are unchanged.

Qualification: 8/8 private PostgreSQL tests exit 0 in three groups.
Real owned TCP and UDP receivers each observed three distinct
synthetic sequences with the same product test-delivery ID; repeated
execution object rejected. Closed owned TCP receiver produced
SEND_UNCONFIRMED and failure audit, no automatic repeat. Stale
revision, same-revision config edit, disabled Destination, changed
count and changed fixture binding all rejected before sender.
No configuration revision, checkpoint, Stream or Route activation.
All private PostgreSQL test instances stopped. No real external
destination or production delivery, TLS/Webhook or public MCP
authority qualified.

## Deployment action review (no execution)

Reuse the existing configuration-review contract and the exact deployment
evidence snapshot. Bind the checkpoint row identity, revision, type and
internal value to the reviewed configuration; do not expose its value.
Describe the selected Route and Stream state changes separately. A disabled
Destination requires a separate explicit configuration decision, never an
implicit enable. Start and Run Now are distinct effects: after any future
approved deployment a fresh runtime review is required, not a chained send.
This review has no mutation, authority, idempotency or execution semantics.

The internal review also binds the exact bounded sample digest and original
expiry; equivalent counts from a different sample cannot reuse the review.

## Revision-bound Deploy and stopped Stream Run Now review

Internal, read-only review of the existing saved configuration and bound
Discovery evidence in one PostgreSQL snapshot. Deploy proposes only selected
Route enabled/status changes and Stream start; never implicitly enables a
shared Destination or clears a Route disable reason. Run Now uses the
existing product semantics of all enabled Routes, not an arbitrary subset.
The initial manual-run profile requires a stopped Stream with no local
runtime owner and exact selected/enabled Route equality. No changes to
public APIs, scheduler, grants, persistence schema or runtime state.
Run Now requires explicit checkpoint absence or exact ID/revision; the existing
Deploy review accepts an explicit reference or binds the observed one. The current
checkpoint contents and bound sample are bound by internal content digests, not
retained or returned payloads or proof of a valid future sync position.
Reuse ConfigurationReview for actor/factory/draft/evidence/impact binding.
The resulting plan is not approval, an executable token, durable idempotency
or a lock spanning dispatch. Source request parity, sync position, independent
receiver proof and approval are still required. Actual execution must reuse
product services with atomic revision/ownership checks; a scheduled Stream
Run Now and concurrent dispatch remain outside this initial review profile.

## Saved HTTP request parity and product Runtime baseline

The saved HTTP Source merge is shared by the preview and runtime loader.
Preview still projects the existing auth block and known HTTP transport
fields only. Explicit headers take precedence over common headers, and
the shared HTTP request timeout resolver uses Stream before Source,
canonical timeout_seconds before the legacy timeout alias, default 30s.
The fixed connector-auth probe timeout and bounded probe transport budget
are not changed. This is header and timeout normalization evidence, not
proof of full authentication, dynamic template, pagination or egress parity.

The existing Run Once API, HTTP poller and Webhook sender are tested
against a fixture-owned loopback source and two receiver paths in a
private PostgreSQL catalog. Success delivers two events to each receiver
after one GET and advances the logical checkpoint; an HTTP 503 on one
receiver holds the logical cursor while successful route progress may be
recorded. The stopped Stream remains disabled. This is a product runtime
regression baseline, not authorization or a transaction binding a Native
MCP review to execution. Source parity beyond this profile, sync-position
validation, independent actual destination receipt and approval remain open.

## Static saved HTTP source request evidence

Within the same read-only deployment snapshot, compare the existing preview
and runtime request builders using the current saved Source and checkpoint.
Initial comparison covers static GET/no-pagination, no-auth, verify_ssl=true
configuration without proxy or templates. Compare the normalized request and
timeout at the current saved checkpoint and without it; report only fixed
statuses and booleans, not request, header or checkpoint values. Separately
compare available masked sample request metadata (method, URL, endpoint,
query/body and timeout); missing or mismatched metadata is unverified.
The metadata is not wire-level or full header/auth attestation. Unsupported
profiles remain unverified. A static request that does not depend on the
checkpoint is not evidence of vendor ordering, incremental correctness,
current connectivity, receipt or execution approval. Existing runtime source
and sync-position readiness blockers remain. No public endpoint, source
fetch, configuration or checkpoint mutation.
Qualification: 12/12 synthetic comparison tests and 1/1 affected private
PostgreSQL deployment evidence test, exit 0, shutdown confirmed.

## Deployment review at the catalog transaction boundary

The caller-owned fresh PostgreSQL transaction rechecks the existing
DeploymentActionReview after locking the Connector, Source, Stream,
Destination, Route, transform and governance inventory, and current
Checkpoint. Existing topology and governance row-lock/revision helpers
are reused. Parent locks protect dependent inserts; catalog state is
reloaded and the previous actor/factory/intent/impact fingerprint checked.
The caller must roll back on rejection and must not retain catalog
locks across external I/O. This recheck preserves all readiness blockers:
it does not itself activate, dispatch, establish runtime admission,
establish vendor synchronization or authorize a mutation. A future
executor needs the existing staged product Route/Stream services and
separately established authority and evidence before committing effects.

## Product Run Now admission order

The existing StreamRunner owns the same process-local and same-host
cross-process run locks. The REST Run Now path supplies an internal
context loader, invoked only after both locks are acquired, before
runtime lifecycle entry. Context rejection releases ownership without
source fetch or run_started. This removes the pre-lock snapshot
window for manual runs. The ordinary preloaded-context runner path
remains supported. This is not a distributed lock or a Native MCP
execution grant. A future reviewed dispatch must still bind the
locked catalog recheck to its loaded context, establish current
authority and evidence, and durably reconcile uncertain external
effects without retaining catalog locks across network I/O.

## Reviewed manual-run context capture

During the existing StreamRunner context-loader callback only, thread-local
admission identifies the exact Stream for which the process and same-host
run locks are already held. Run-once preflight ignores only those enclosing
run locks; separate scheduler worker ownership remains a rejection.
The caller can recheck the existing DeploymentActionReview in a fresh
catalog transaction, load the exact selected enabled routes and checkpoint
in the same locked snapshot, and copy the runtime payload before ending
the transaction. An explicitly observed absent checkpoint is represented
by an envelope with a null value, not a request to read the checkpoint
again. Catalog locks are not retained over external I/O.

This is internal snapshot evidence, not a dispatch grant. The returned
review retains all evidence and approval blockers. The qualification test
deliberately stops before dispatch; a production executor must reject
unresolved blockers, establish authority, and durably reconcile effects.

## Atomic selected Route and Stream start primitive

The existing runtime control service now composes the existing staged
Route update and Stream start services in one caller-owned transaction.
It checks stopped current Stream state, complete disabled Route inventory
and revisions, explicit nonempty selection, enabled selected Destinations,
and absence of a selected Route disable reason. The private database test
exercises the staged product operation after the locked deployment review;
a Start failure rolls back both Route and audit effects, and unselected
Routes and checkpoint remain unchanged. This primitive does not resolve
review evidence blockers, authorize activation, reserve cross-process
runtime admission, enable a live scheduler, or mount an MCP executor.
The future trusted executor must establish those prerequisites and hold
the complete locked review transaction until effects commit.


## Persisted fixture delivery reservation

Reuse the existing PostgreSQL advisory-lock and product audit pattern
for a trusted caller's stable attempt ID (32 lowercase hex characters).
Recheck the exact reviewed Destination under its existing row lock,
serialize the attempt key, and commit the reservation before any send.
Recheck configuration again in the existing sender transaction. The
existing bounded sender uses the reserved ID as the synthetic delivery
ID. A recreated session factory or concurrent identical attempt cannot
dispatch again while the reservation or final audit row remains.
A fresh ID represents a distinct trusted test intent; it is not an
automatic retry. Audit queries match exact attempt IDs, not the latest
N events. Persisted outcome reads distinguish no record, adapter
completion and uncertainty and verify the review fingerprint and actor.
Missing terminal evidence, failure or inconsistent records are uncertain,
not proof of non-delivery; never automatically retry. The reservation
does not establish actual receiver ingestion.

This is a bounded internal fixture candidate, not a permanent operation
ledger or general Run Now/Deploy recovery. Audit retention, durable
approval identity across process restart, recovery when the configuration
has changed, indexing at scale and the production retention policy remain
open. No schema, public authority, activation or production changes.

## Internal manual Run Now attempt and lifecycle correlation

The existing StreamRunner accepts an optional internal ManualRunAttempt
only together with its admitted context loader for the same Stream.
The current reviewed context capture can bind the exact Stream, review
fingerprint and actor to that attempt; all review blockers remain intact.
The caller must separately establish approval and reject unresolved
blockers. This is not a public or REST idempotency API.

After context loading under the existing process and same-host run
locks, the existing short-session commit path serializes the operation
UUID with a PostgreSQL transaction advisory lock and commits a product
Audit Log reservation. Reject an ID already recorded by either the
reservation or Delivery Log. No source I/O begins before the reservation
commit. The same UUID becomes the existing Runtime run_id. Ordinary
unreserved runtime calls keep generating their own UUID. Backfill, dry
run and replay-window contexts cannot use this internal path. Replay
event creation already carries run_id in its delivery context; the
existing creation/failure telemetry now also records that ID.

Outcome inspection binds the reserved identity, Stream and exact
review fingerprint, without reading or returning raw configuration or
checkpoint values to the caller. Only exactly one committed run_started
and run_complete, without contradictory lifecycle evidence, establish
RUNTIME_COMPLETED; this is not delivery success. Preserve the persisted
checkpoint_updated, delivered/failed counts and retry_pending flags
when present. A reservation without complete evidence, including a
failed run or an abrupt process exit, is OUTCOME_UNCONFIRMED. If only
runtime evidence survives retention, reject the unbound lookup rather
than authorize reuse. No automatic replay, cursor rewind or checkpoint
advance is performed by recovery. A fresh operation ID is a distinct
intent, not a safe retry of an uncertain operation.

The existing audit retention and delivery-log retention bound the
evidence/replay guarantee. This is not exactly-once delivery, a permanent
operation registry, a distributed scheduler lock or the production
approval/dispatch path. Retention policy, restart-safe approval storage,
operator reconciliation of unknown effects across distinct attempt IDs,
production executor authorization, and the exact-HEAD integration gate
remain open.

## Atomic selected Deploy commit receipt

The existing stage_selected_stream_start transaction optionally records
an internal DeployCommitAttempt. Deploy and Run Now share only the
validated operation identity/actor contract, with separate UUIDs and
effect-specific semantics. The locked catalog recheck binds the Deploy
attempt to the exact actor, reviewed fingerprint, selected and unselected
Route IDs. The existing stage checks compare the actual complete Route
inventory and selection with that identity, and serialize the operation
UUID using a PostgreSQL transaction advisory lock. A successful commit
writes the product Audit Log receipt in the same transaction as all
selected Route and Stream effects. A receipt failure rolls back the
activation; there is no separately committed reservation for this
pure catalog operation. The receipt contains post-effect Stream and
Route revisions, no payload, credential or checkpoint value.

Read historical evidence using a new read-only session, not the staging
transaction. A lost response can be reconciled against the exact
operation ID, actor, review fingerprint and selected/unselected inventory.
A committed receipt does not imply the Stream remains running or that
the scheduler performed delivery; it remains historical after later
configuration changes. Same-ID replay is rejected while the audit
record survives. No record is not authorization to retry. Existing
audit retention and recovery policy remain authoritative; operation
UUIDs are not authorization tokens. No public endpoint, deployed
scheduler, approval issuance or readiness blocker clearance. Tests
exercise an explicitly owned isolated catalog effect while the review
still has its production blockers.
