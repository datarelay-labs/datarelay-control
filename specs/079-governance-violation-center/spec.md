# 079 — Governance Violation Center (M19.1)

## Goal

Policy-centric violation feed for Governance Operators from existing runtime data.

## Scope

### In scope

- `app/governance_violations/` — read-only violation view service
- `GET /api/v1/governance/violations` — list with filters
- `GET /api/v1/governance/violations/{id}` — detail
- Violation Center UI at `/governance/violations`

### Out of scope

- Runtime enforcement wiring
- Approval workflow
- Quarantine / Replay engine changes
- New violation DB table

## Data sources

- `stream_quarantine_events` — primary violation rows
- `governance_policies` + `stream_policy_assignments` — link to the policy whose name was stored with the hold; never a policy activated later
- `stream_replay_events` linked to the held event — REPLAYED status

## Violation status

| Status | Derivation |
|--------|------------|
| QUARANTINED | quarantine row pending |
| RELEASED | quarantine released, no replay of the held event |
| REPLAYED | a replay job of this held event was delivered |
| OPEN | discarded or unresolved |
