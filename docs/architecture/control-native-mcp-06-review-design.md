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
