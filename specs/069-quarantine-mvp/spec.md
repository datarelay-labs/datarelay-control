# M12 Quarantine MVP

## Scope

Policy-driven and manual-source quarantine of protected delivery payloads. Operator release and discard only.

## Pipeline position

Sensitive Detection → Protection → Policy → **Quarantine** → Destination

## Excluded

Auto release, auto approval, classification engine, replay auto-creation, enriched event storage.

## Checkpoint

- `quarantined`: no destination send, no checkpoint update
- `released`: destination send success → checkpoint may advance
- `discarded`: no checkpoint update by the discard itself. The discarded source events of the held
  checkpoint window are resolved for that Route: the next poll leaves them out instead of quarantining
  them again, and the checkpoint advances when every Route of the batch is delivered or resolved.

## Release

Uses stored `protected_payload_json` only; no mapping, enrichment, protection, policy, or replay.
A polled source event is held by one open record per Route. When later events arrive while the checkpoint is
held, the new record contains only the events that no open record holds in the same protected form.

Runtime bookkeeping keys (`gdc_*` watermarks and locators) stay in the stored payload for the checkpoint and
are never sent to a destination. Each Route send is logged like a normal delivery (`route_send_success` /
`route_send_failed`).

## Require review

A `require_review` decision (spec 096 section 20) is not delivered. Its events are held as a quarantine record
with the reason `policy:require_review:<decision reason>`, so an operator can release or discard them. Preview
and backfill runs record nothing.
