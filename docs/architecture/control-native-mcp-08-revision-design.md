# MCP-08 — revision-safe internal scalar rollback

Status: internal candidate, not public mutation authority. Authority:
Control Native MCP Charter, existing product configuration history and
revision-bound Stream/Route services.

## Scope and design

Reuse platform_config_versions, current entity tip and existing
ConfigurationReview. Initial eligible fields are Stream polling_interval
and Route failure_policy, drawn from the product safe scalar rollback
profile. Restore the selected historical scalar, not the entire
snapshot; other historical fields are intentionally not applied. A
complete snapshot can implicitly enable a Stream, restore a delivery
target or delete a Mapping. Those effects are not authorized by this
internal scalar candidate. No new persistence table or rollback engine.

The read-only review binds the exact historical row, entity, Stream,
side, monotonic current tip, live updated_at, current/historical snapshot
digests and actor. Route history must refer to the current Destination
association. Only the scalar before/after is projected. Raw configuration,
credential and checkpoint content are not returned. Reject missing
history, wrong scope, invalid scalar or unchanged value.

During apply, preserve the existing Administrator-only snapshot apply
RBAC via evaluate_http_access; this is a role check, not authentication
or approval. A trusted internal caller must separately establish current
authenticated authority and explicit approval. Acquire the existing
same-host worker and run locks before the short PostgreSQL transaction.
Lock the Stream and applicable Route, require disabled STOPPED Stream,
recompute the reviewed inputs and reject any stale revision or changed
review. Use stage_stream_update or stage_route_update to apply only the
scalar. Verify the resulting existing snapshot differs only in that
field. The new monotonic history row and actor-bound rollback audit
receipt commit atomically with the product change. Do not change
Checkpoint, Stream activation, scheduler or external delivery.

A repeated old review cannot mutate again because the live revision
and history tip advanced; concurrent same-review requests admit at
most one commit. A fresh read-only session can recover the historical
receipt by exact review fingerprint, draft and actor within the original
trusted review context. Receipt failure rolls back product changes and
history. Missing receipt does not authorize retry.

## Qualification and remaining limits

Seven private PostgreSQL cases pass in two groups: Stream and Route
scalar restoration, unchanged checkpoint identity/value/revision, new
monotonic revision and historical receipt, same-review duplicate
rejection, concurrent single commit, live revision/runtime ownership
rejection, historical snapshot tamper rejection, receipt failure rollback
and existing product role denial. Tests use isolated role fixtures,
not live OAuth mutation grants.

No public apply or MCP exposure, full snapshot rollback, credential
restoration, activation rollback, Mapping deletion/recreation, or
distributed scheduler exclusion qualified. At the initial scalar-rollback commit, receipt recovery required
the original process-local review. The subsequent feature batch adds
exact original draft digest + fingerprint + actor lookup in a fresh
factory. Older receipts without that digest are not reconstructed;
audit/history retention bounds historical proof. External client acceptance and production
authority remain open. Existing product REST behavior is unchanged.

## Remaining implementation batches (owner direction: implementation first)

A. Complete the product tool integration: bounded revision inventory,
scalar rollback preview, deployment preflight, typed existing-service
configuration/update/processing/recovery/execution contracts. Keep the
read grant read-only; only explicitly supplied trusted effect providers
may register mutating contracts. No default write grant, public mount,
new approval authority, egress exception or synthetic production receipt.
Use existing RBAC, history, revision and runtime services. No migrations.

B. Cross-product workflow: client-side Reach documentation -> Control
validated intent -> Link authorized connectivity observation. Control
remains independently functional; external tool output is untrusted
advice, never approval or receipt. No product-to-product credentials
or network proxy.

C. Consolidated affected tests, real client qualification, runtime
failure/recovery, performance tuning and exact-HEAD gates. During A/B
use cheap compile/schema/affected smoke checks only; do not claim
acceptance or release from implementation. Preserve existing full
user gates and any platform/owner approval boundaries.

### Feature-integration batch

The authenticated, unmounted resource catalog now includes bounded
revision history, scalar rollback preview, checkpoint revision, saved
deployment reference, deployment preflight, and optional cross-product
HTTP onboarding planning. The existing read-only grant, live account
checks and target GET role checks remain in force. Deployment reference
capture uses only IDs and revisions, explicit selected Routes and a
complete bounded inventory; oversize references fail rather than
truncate. The preview does not emit private review bytes or checkpoint
values. Source/deployment readiness blockers are unchanged.

The explicitly opt-in reviewed lifecycle registration adds review
projection, topology update, rollback, Deploy, Run Now and historical
receipt/outcome contracts. These are schemas/adapters for trusted
host-owned providers, not a registered write resource server. The
remaining implementation must bind actual authenticated product
authority and exact approval/evidence to these providers, with no
default grant or fixture authority in product operation. Do not equate
schema registration with execution qualification.

Reach and Link remain optional independent products. Repository READMEs
were inspected (Reach blob e4efc4a85e80f3e545ea7b979810e38730eef776;
Link README current inspected default branch); do not infer released
client support or an exact public endpoint from their development
documents. The typed onboarding planner validates only a supported
declarative HTTP candidate and returns client-side handoff steps. It
does not call the external products, forward credentials, alter network
policy or certify actual cross-product E2E.

Implementation-first acceptance: finish product-owned authenticated
execution/evidence binding and supported authoring scope before the
consolidated regression/performance/client phase. Keep targeted safety
smoke checks for changed contracts; run full matrix once the feature
candidate stabilizes. Production deployment and new authorization
grants remain subject to the existing explicit approval requirements.

### Product-owned effect provider

Reuse the current signed Control human session and existing route RBAC.
One unmounted host-owned session holds at most one exact reviewed
operation and one short-lived discovery sample. The host obtains review
from existing product services and independently presents the exact
intent for explicit human approval; the approval entry point is not
an MCP tool. Every review, approval, apply and read rechecks the current
JWT and binds the original session JTI. No bearer credential, approval
flag, pinned network route or fixture receiver comes from MCP arguments.
A consumed review is never automatically retried, including on failure.
This is an internal execution adapter, not an OAuth write scope or new
product-wide approval service. No DB migration, public mount or new grant.

Only the existing bounded HTTP, stopped topology, transform, governance,
scalar rollback and owned fixture send profiles are eligible. Deploy/Run
Now reviews and historical evidence reads use the existing contracts;
unresolved source/sync/receiver evidence must reject effects. No synthetic
positive evidence or removal of existing readiness blockers. Test with
private PostgreSQL and real signed fixture accounts, including denial
without explicit approval, changed actor/session, stale draft, revocation,
and single consumption. Broader client and performance qualification
remains WP-III.


The host binding registers the existing tool families with the concrete
ProductEffectSession and offloads blocking operations to the worker
pool. The previous unbound Run Now tool is omitted. The exact review,
operation UUID and checkpoint are bound before reviewed Deploy/Run Now.
Deploy rechecks under the existing locked catalog transaction and stages
the atomic receipt; Run Now reuses the existing capacity semaphore,
admitted context loader, durable reservation and lifecycle evidence.
The provider refuses to authorize either while independent evidence
is unresolved. These guarded positive branches are not yet qualified.
The human approval UI/host transport, general egress admission and
external client write access remain unmounted.

Private SDK/product smoke: real Control fixture login, owned loopback
HTTP source, Connector creation, discovery and schema selection, disabled
topology creation, transform and governance, actual SDK topology update
and scalar rollback, historical receipt; negative exact draft, session,
role, token epoch, duplicate consumption and deployment evidence checks.
Tests are in the optional MCP probe suite so the product backend does
not require the optional MCP SDK at import time. Full user E2E and
performance tuning remain deferred.

### Close the disabled Destination authoring gap

A newly created Destination is disabled; existing synthetic Test Send
requires an enabled target. Permit an explicit, revision-reviewed
Destination enable through the existing topology update and destination
stage service, only for a single disabled Route of a stopped Stream.
Reject shared/dynamic/failover targets and any retained replay,
quarantine or backfill work in the affected scope. Enabling the
Destination alone does not start the Stream or Route, send data,
release held records or advance a checkpoint. No implicit activation
or disabling operation. Require a review even from the legacy internal
update entry point; the host provider separately enforces human
approval and current RBAC.

### Independent Source, sync and receiver observations

The existing HttpPoller now has an internal optional one-request bounded
transport, preserving the normal Runtime path. A separate host-approved
probe captures the exact saved deployment, Source configuration, Stream
request and Checkpoint reference/value digest before I/O, executes the
real poller request construction with the authorized bounded route, and
rechecks context after I/O. It requires exact response/sample parity and
an explicit static full-poll profile (no vendor incremental/cursor
semantics). No source payload, checkpoint value or header is returned
to MCP. The proof is short-lived and bound into the deployment review
fingerprint and locked recheck.

An owned UDP socket can independently observe the existing synthetic
test-send sequence. Verify exact ID, count, sequence, target revision,
actor and both persisted reservation/completion audit rows. Adapter
completion alone never marks receiver confirmed. Only host-owned
loopback UDP observation is supported here; arbitrary external SIEM
ingestion is not inferred. A Destination created with a bounded explicit
Syslog timeout can use this existing test-send profile.

A successful observation clears the corresponding source-request,
static sync-position and selected-destination receipt blockers only for
the exact current review. A bounded source request is not ongoing
runtime egress authority: RUNTIME_EGRESS_AUTHORITY_UNVERIFIED remains
until the actual deployment/Run Now authorization boundary is supplied.
No automatic recurring grant, production activation, incremental vendor
support, external receiver authority or new public tool is introduced.

### Qualified one-shot Runtime execution

A separate trusted-host-approved Run Now can supply an exact bounded
probe route (not a tool argument). Its digest must match the prior
runtime probe at the current reference; every selected Destination
must have a current verified owned UDP test receipt and the host's
original bound receiver socket must still be live at dispatch and in
the admitted context loader. The existing StreamRunner receives the
bounded HttpPoller instance; ordinary scheduler transport is unchanged.
The original capacity semaphore, run locks, reservation and lifecycle
journal are reused. No new persistent egress grant is minted.

The isolated signed-login journey observed four actual GETs, all three
synthetic test events, and all twelve actual mapped/protected runtime
events on the receiver. The checkpoint was absent before the run
and updated only after the successful Runtime cycle; Stream scheduling
remained disabled. The persisted Runtime result remains distinct from
the independently inspected run payloads (receiver_confirmed is false
on ManualRunEvidence). The positive case uses an existing product Route
enable stage in the private fixture, not scheduled MCP Deploy.
Checkpoint drift rejected the previously bound evidence. Recurring
Deploy still lacks its ongoing egress/approval host binding. TCP/TLS,
Webhook, arbitrary external receivers and vendor incremental semantics
remain unqualified for this profile.

### Scheduled network admission

Scheduled execution is not a long-lived MCP bearer or a reuse of the
short-lived probe approval. The server owner may configure an exact
per-Stream restricted network profile independently of MCP. Default is
empty. The initial qualified profile is static HTTP full poll and
literal loopback UDP receivers in development/test only. Production
and arbitrary external profiles remain unavailable. No policy is
installed or changed in a running environment by this work.

A nullable internal Stream field persists only the selected profile
digest in the atomic selected-Route start transaction. The scheduler and
manual runtime share the original StreamRunner and loader; on every
cycle the restricted context must match the current server policy,
Source, Stream and selected Route/destination identities. The source
uses the existing single bounded transport; each delivery checks the
actual destination against the restricted Route target. Policy removal
or drift fails closed. Ordinary Streams without this field retain their
existing transport. Existing product edits cannot clear the internal
field by replacing config_json; stop remains the ordinary product
operation. No new scope, grant, privilege, credential, scheduler or
approval store. Schema change is additive; downgrade refuses to drop a
live binding. External collector and production qualification are
separate, not asserted by a loopback result.

Qualification: the existing Generic HTTP create path adds its two
standard JSON headers; only those exact values (or no headers) are
accepted by this profile. Independent Scheduler.run_stream_by_id
invocations after closing ProductEffectSession observed two batches of
12 distinct events, protected fields and committed checkpoint updates.
Removing the test-process network policy prevented any additional
source request. This is actual scheduler-loader/StreamRunner
qualification, not a timed supervisor, production, external-client or
external-receiver acceptance. The profile must be supplied by the
deployment owner and is intentionally unavailable in production.

### Exclusive numeric cursor authoring

Reuse the product's incremental_fetch, pagination and shared HTTP request
builder. The first live-qualified profile explicitly declares exclusive
positive numeric per-event cursor semantics (initial position zero).
Two separately bounded requests to the same host-approved resource
verify the initial response and exact suffix after a real sample
boundary. The server-owned observation is bound to sample, Source
revision, record selection and checkpoint choice, expires with the
sample, and is never supplied by the MCP caller. Only a verified
choice may be saved as disabled topology; no initial checkpoint write.
Opaque envelope tokens, timestamps and arbitrary query parameters are
not promoted from candidate analysis. Runtime must validate raw cursor
ordering and hold the position on failed delivery; mapping or protection
must not determine the fetch cursor.

The current supported cursor profile is deliberately explicit:
incremental_fetch.strategy=cursor, cursor_field (event-relative),
cursor_semantics=exclusive_numeric, exactly one checkpoint.next_cursor
query parameter and matching Cursor based pagination. It is not an
envelope-token or generic page-number traversal. Initial request position
is zero; positive safe-integer IDs must strictly increase. The bounded
transport accepts a numeric query only when the host supplies the exact
approved tuple; ordinary discovery still disallows query overrides.
Existing static scheduled profile fingerprints are unchanged.

The existing StreamRunner checks the raw cursor batch before mapping and
writes the canonical cursor aliases in its normal successful-delivery
checkpoint transaction. It requires full delivery for all required Routes
in this profile, including a healthy Route already confirmed by the
existing held-window source fingerprint evidence. No checkpoint is
seeded by discovery, review or topology persistence. Runtime proof and
scheduled deployment of the profile initially require an absent
Checkpoint; separate fresh-position qualification of already advanced
Streams, opaque tokens, timestamp windows and general vendor multi-page
protocols remain outstanding. The owner-configured restricted network
profile must additionally bind the exact cursor field and parameter.
No production policy or credential changes.

Qualification in the existing private PostgreSQL catalog: signed-login
journey rejected the source that ignored the cursor, verified initial
12 records and the exact six-record suffix at cursor 6, persisted a
disabled Stream, obtained the independent destination test proof and
committed Deploy. After the MCP session closed, two real Scheduler
loader/StreamRunner cycles requested after=0 and after=12 and independently
delivered all 24 distinct mapped/protected events. The persisted cursor
advanced to 12 and 24. An upstream replay of already processed IDs at
after=24 was rejected before delivery; the cursor stayed 24. Removing
the profile prevented subsequent source I/O. The existing adapter
failure-injection regression separately verified a required Route failure
holds the raw cursor, and the recovery sends only the failed Route and
advances without depending on mapped event ID. This is isolated vendor
fixture qualification, not verification of an actual external vendor
deployment or opaque pagination contract.

### Existing Source credential and TCP receiver integration

SavedHttpConnectorReference is the existing credential handle: the
Connector/Source identity and both revisions select the current saved
Source, never a credential value or a new grant. Bounded discovery
and the existing HttpPoller support the same non-refreshing product
Basic, Bearer and header API-key strategies. Accept canonical product
fields and the existing unambiguous legacy normalization aliases.
Credential-bearing resource calls use the saved target, standard
nonsecret common headers, no stream header override, no query-carried
credentials, redirects, proxies, session login or token acquisition.
The existing authentication executor and strategy registry supply
the credential; no credential is returned in discovery, source or
deployment results. Known credential literals echoed in JSON keys,
values or response headers are rejected by bounded transport before
preview or runtime consumption; credential-bearing error response
bodies are not returned. This is not a general data loss prevention
claim for arbitrarily transformed secrets. HTTPS verification and
existing literal loopback test-only HTTP restrictions remain intact.

For independently approved scheduled execution the server owner may
add a credential object to the existing per-Stream restricted network
profile, containing only source_updated_at and auth_type. The exact
Source revision and strategy must match at reviewed deployment and
each execution. A revision change requires a fresh policy decision,
rather than automatically consuming a different credential. Existing
unauthenticated policies keep their prior fingerprint. No credential
value or credential digest is stored in the new policy.

The previous UDP observation also supports the existing legacy TCP
Syslog sender. A trusted host supplies the original bound listening
socket; the observer reads bounded newline-framed messages and checks
the exact synthetic attempt, sequence and saved Destination revision
against the committed adapter audit. The same restricted scheduler
profile may explicitly select SYSLOG_TCP per Route, with the original
UDP default preserved. Both transports currently require an owned
loopback receiver in the development/test profile. No external SIEM
readback authority, external network permission, production settings,
TLS receiver or public write transport was installed.

Actual private signed-login qualification used an existing
Bearer-authenticated Source created by the ordinary product service
with a synthetic fixture secret, metadata-only reference, approved
discovery and runtime probe, independently observed TCP test sequence,
and committed Deploy. After MCP closed, two real Scheduler invocations
delivered 24 distinct mapped/protected events and updated checkpoints.
All four HTTP requests used the fixture's expected authentication.
Source revision drift stopped additional requests without rotating a
credential. Separate real HTTP transport tests verify Basic, Bearer
and header API-key wire headers, known secret echo rejection and
unsupported-auth/override rejection. This is actual transport and
product-service qualification in a private catalog, not an external
customer or production qualification.
