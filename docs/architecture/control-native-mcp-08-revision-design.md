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
distributed scheduler exclusion qualified. Receipt recovery still
requires the original process-local review, and audit/history retention
bounds historical proof. External client acceptance and production
authority remain open. Existing product REST behavior is unchanged.
