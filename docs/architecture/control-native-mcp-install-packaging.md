# Native MCP optional dependency packaging

**Scope:** candidate packaging for the existing native Control API service.
No production installer execution, client enrollment, grant migration or
service activation is authorized by this document.

The existing native installer owns the product runtime lock, platform
preflight, offline wheel bundle, first-party wheel integrity, API/scheduler
systemd units and deployment lifecycle. The MCP profile is optional and
uses the same product virtual environment; it does not introduce another
API listener, scheduler or dependency resolver at installation time.

## Lock contract

- `requirements-mcp.txt` is the explicit SDK input.
- `requirements/mcp-native.lock.txt` is its fully pinned, hashed Linux
  Python 3.12 dependency closure, resolved against the existing
  `requirements/runtime.lock.txt` constraint file.
- The optional lock records the exact SHA-256 of the base runtime lock.
  Every shared package must have the same version and hash set.
- The verifier rejects stale base locks, changed shared pins/hashes,
  unpinned requirements, duplicate entries, and SDK source-pin mismatch.
- The existing native installer platform gate and pip-tools 7.5.2 are
  reused by `scripts/native-install/build/compile-mcp-lock.sh`.
  Compile and verify again after the native base lock changes. Never
  silently update the base lock to make an optional profile resolve.

The independent native installer branch at `337848e9` supplied the
qualification base lock (SHA-256
`f0b0fc42f8b6353542062eb0c35dd6cea2c63ebafb59116b04bc0904f8c9a01a`).
The resolved base contains 54 distributions; the optional closure
contains 28, of which 16 are identical shared pins/hashes and 12
are additional distributions.

After the installer branch is integrated, use its existing build and
bundle pipeline to include the optional wheel closure and lock. The
build verifier must pass before a bundle is published. The native bundle
installer must install both lock files together with its existing
first-party hash lock using the existing offline wheelhouse:
`pip install --no-index --only-binary=:all: --require-hashes`.
Do not install from the network on a target system. The default native
profile keeps its existing base lock and does not select the optional
MCP systemd drop-in.

The isolated qualification downloaded the 28 optional wheels with
hash verification, then installed both closures and the existing
first-party Rust/security wheels into a fresh venv entirely offline.
`pip check`, imports of Control and MCP, and SDK contract construction
passed. This is dependency compatibility evidence, not a released
installer bundle or a live service migration. The actual integrated
native installer, versioned grant schema, explicit client enrollment,
TLS proxy authority, real service restart and external client acceptance
remain separate gates.

## Native unit ownership integration

The existing unit receipt and transition engine own optional MCP unit
files; an operator-created drop-in must never be adopted by filename or
matching bytes. For the unit-file layer, an explicit immutable
`with_mcp` selection adds exactly the existing MCP API drop-in to the
normal inventory. The base receipt format remains unchanged; selected
MCP receipts record the profile and require the same explicit selection
on inspection, repair, same-profile upgrade and compensation. Dedicated
PostgreSQL and MCP share the API drop-in directory without duplicating
directory ownership. Loaded definitions must match the selected inventory.

This increment is a unit-file ownership primitive, not host activation.
The existing host installer still selects the base service. Host plan
binding, explicit schema/configuration admission, profile transitions,
retained reinstall/history projection, API-only restart/disable and
independent scheduler continuity must be implemented and qualified
before the optional profile can be activated by the installer. No
existing installation is migrated by this change. Strict signed-bundle
inventory and explicit authority checks remain unchanged.

### Authenticated profile admission

The pre-venv verifier now derives optional MCP identity from the signed
payload's exact hashed runtime lock, identical installer/release schema
and drop-in files, identical consent entry points, and strict component
inventory verdict. Consent HTML by itself does not select MCP. The
optional identity and lock digest are included in the private preparation
receipt and read-only host plan digest; legacy base plans remain
unchanged. Neither the identity nor the dry-run digest is service
activation authority. All existing host lifecycle entry points refuse
optional bundles until configuration/schema admission and complete
profile-aware host resource projection are qualified. Standalone inactive
preparation remains available. This prevents an optional artifact from
being silently activated or admitted as an ordinary base installation.

The authenticated immutable Ubuntu snapshot collection may retry transient
transport failures up to three times per APT acquisition. Offline local
planning remains non-retrying. No snapshot substitution, mutable mirror,
unverified package, relaxed signature policy, or host package installation
is introduced.

### Prepared candidate configuration and schema admission

An optional inactive preparation receipt records the canonical sealed
release digest and extracted payload inventory digest, in addition to the
authenticated profile lock digest. The internal host admission adapter
requires a completed preparation and the same signed artifact/manifest,
release path, payload inventory and plan. It runs the candidate's
existing configuration parser with the exact protected operator JSON bytes
on stdin (not credentials or configuration in command arguments).
The canonical HTTPS authority derives from the explicitly named nginx
site and HTTPS port; default 443 is omitted, non-default ports are
preserved, and wildcard/implicit names and ambiguous authorities refuse.
The ordinary authenticated product environment and database URL must
remain unchanged; host/test database overrides are refused.

The schema check uses a single bounded PostgreSQL 16 repeatable-read,
read-only transaction, confirming exact catalog, role, database OID,
single current product Alembic revision, unshadowed tables and the
existing six-table v1 validation. The receipt binds the operator
configuration SHA-256, product environment digest, plan, artifact,
payload and sealed release to the returned catalog evidence. Re-read
inputs after the check and refuse any change. This evidence is not an
authorization, and must be re-admitted under the lifecycle lock before
any future effect. The normal base installer and existing startup
remain unchanged. A future profile transition must integrate this
admission with durable ownership history, explicit configuration
publication and API-only restart, preserving scheduler and grants.
The existing disposable restricted-role PostgreSQL CI fixture explicitly
provisions only its own test schema, tests refusal before provisioning
and exact readiness afterward, and never provisions a live catalog.

### Optional configuration ownership and runtime continuity

The configuration publication primitive accepts only the exact admitted
operator bytes, existing protected configuration directory and existing
service group. It records admission digest, file digest, directory
identity and new file inode before no-replace publication. The final file
is operator-owned and readable by the existing service group (0640);
the private journal does not contain raw configuration or database
credentials. Interrupted publication can be confirmed only by matching
the recorded inode and content. Compensation preserves foreign or changed
files and retains its terminal removal receipt. This is a private
filesystem contract, not a public installation command.

Effective optional resource observation combines the existing unit
ownership receipt and the admitted configuration. The loaded service
adapter selects the exact expected drop-ins explicitly. Read-only
scheduler continuity checks compare MainPID, InvocationID and monotonic
process start across API states, not merely active/inactive labels.
Ordinary base lifecycle admission rejects either an optional config
or its journal; no incomplete optional operation is silently adopted.
The legacy base receipt remains unchanged. A host profile transition
must still integrate resource publication with the existing lifecycle
history, API-only service actions and recovery before it can be enabled.

### Journaled API-only profile transition contract

The internal transition engine binds the existing committed installation
and terminal upgrade history to the exact effective release seal,
revision and optional admission. It permits opposite API profiles on
the same authenticated MCP-capable release only; no current pointer,
packages, product migration, grant DDL or scheduler operation is part
of this transition. The private drop-in overlay records its directory
and file ownership before publication/removal. The original base
unit receipt is unchanged, and disabling the overlay retains the
admitted configuration. Both dedicated and external database layouts
use the existing unit ownership verification. Independent observations
verify the logical resource profile, loaded definition, API state,
health, and scheduler process identity after each phase.

The journal records stop API, change resources, reload units, start API,
and verify in that order. Only fixed API service stop/start jobs and
manager reload are used by the service adapter; stop propagation and
start dependencies are checked. Successive transitions archive the
exact terminal predecessor and verify content-addressed lineage.
Uncertain effects are never automatically replayed. An interrupted
file intent is reconciled only by its owned inode/content or confirmed
absence in its exact directory. A fully observed target or restored
source may close the transition; a mixed state requires further
owned recovery. No public command invokes this internal engine yet.
Cross-release profile history projection, concrete authenticated host
adapter composition, service restart qualification, grant persistence
and external client acceptance are not established by private fixture
tests. Existing public optional host activation remains refused.

### Concrete same-release host adapter and explicit completion

The internal profile host composes the existing authenticated preparation
and committed-resource checks with the canonical API systemd adapter and
the owned drop-in projection. Initial qualification is limited to an
already committed first-release MCP-capable base runtime: original plan,
account, directory, product configuration, database identity, nginx and
TLS receipts must match. The optional schema must be explicitly ready.
Configuration staging is a separate confirmed operation; it does not
restart API or scheduler, write grants, or replace operator files.

The host adapter derives source and target logical resource digests from
verified base units and the sealed MCP drop-in, and independently observes
the loaded service profile. When the API is active, pinned loopback TLS
health and exact public OAuth metadata distinguish the enabled profile
from the base SPA/404 response. No credentials, tokens or client creation
are involved. Recovery can complete only the exact durable prefix or its
one outstanding effect, after fresh admission and explicit confirmation
of the journal digest. A separately confirmed file reconciliation resolves
an interrupted owned drop-in intent with the API stopped. No completed
effect is replayed; an unknown or later state and scheduler drift refuse.

The private PostgreSQL qualification also retains a revoked grant and
client tombstone across engine disposal/reopen and schema re-admission.
This is database persistence evidence, not a real optional service
restart. The public optional bundle effect gate remains closed: a strict
MCP-capable initial install, actual systemd/HTTPS service qualification,
cross-release profile history and retained reinstall remain separate
work. No test-only inventory admission has been widened.

The existing hosted functional-attach scenario additionally exercises a real
API-only stop/start on its signed disposable **base** installation, compares
Scheduler process identity and original ownership receipts, rechecks HTTPS
and the independent alongside fixture, and explicitly records that optional
MCP was not activated. This avoids granting a test-only optional bundle
exception.

### MCP-capable initial BASE installation

A separate internal fresh-host backend accepts only a strictly authenticated
MCP-capable artifact and an explicitly confirmed fresh plan with canonical
HTTPS authority. It independently re-extracts the signed archive and compares
the full verified payload inventory, then re-runs the existing fresh-host
planner before any installation effect. It reuses the existing transaction
and service unit inventory with BASE selected; it does not stage the MCP
drop-in, publish the operator MCP configuration, provision the optional
schema, or enroll a client. The ordinary public and base lifecycle dispatch
remain unchanged and refuse optional bundles.

Preparation at the final versioned path records the exact runtime profile,
manifest and artifact identity, canonical verification evidence, sealed
release digest and payload inventory digest. The immutable original
install-state projection records initial API profile BASE and the digest
of that preparation. The committed reader rejects missing, inconsistent
or changed evidence. The same-release profile host takes preparation from
that original receipt, rather than trusting a caller-supplied preparation.
Planning acquires the existing lifecycle lock; effect admission reuses
the already-held lock to avoid nested locking. Recovery of an interrupted
first install requires the exact signed artifact and original confirmed
plan and uses existing compensation, not automatic replay.

The signed synthetic fixtures validate actual signature reauthentication,
private preparation and committed receipt binding, and simulated ordered
transaction execution. They do not install an MCP-capable signed bundle on
an actual OS host. A strict qualified optional artifact, real initial
installation, optional activation/disable qualification and cross-release
or retained-reinstall support remain separate gates.

### First MCP cross-release staging and re-admission

Use the canonical native upgrade journal rather than a separate current
pointer or independent upgrade database. The first private upgrade stage
requires the original committed MCP-capable installation, an owned
configuration, a terminal BASE profile with the MCP listener disabled,
and a strictly newer authenticated MCP-capable artifact. Record the
confirmed request, original history, source admission, source resource
digest, config receipt digest, profile history and scheduler identity
before candidate preparation. The pending-stage profile adapter is
observation-only; no concurrent MCP profile operation is admitted.

The target is prepared at its final versioned path and independently
re-admitted with its own lock, seal, config parser and PostgreSQL
schema checker. For this initial compatibility class the existing
catalog OID, role, authority, configuration digests, PostgreSQL version,
product migration head and optional schema v1 must remain the same.
The v1 SQL artifact, base unit digests, product environment and package
closure must be unchanged. Candidate runtime lock identity can differ,
but both bundles must independently pass strict verification. Read-back
checks the exact stored source request, target seal and compatibility
projection against fresh inputs. Unknown/failed staging retains its
intent and requires reconciliation, not automatic replay.

A staged MCP compatibility receipt is part of the existing immutable
upgrade preparation digest, is explicitly non-activating and cannot
enter the ordinary upgrade Execution or run_transition. In particular,
a historical full database dump restore is not an acceptable generic
rollback for MCP because it could resurrect revoked grants. The
private initial backend refuses ordinary upgrade activation, rollback,
restore and retained reinstall staging. Actual same-revision version
switch, owned configuration receipt re-binding, cross-release profile
history, grant-safe rollback and retained epoch execution remain open.
Migrations that change the schema or product revision require a distinct
compatibility and recovery contract. No fixture allowance or public
installer authorization is widened by this private staging contract.

### Same-revision release switch and interrupted compensation

The private compatible-release backend now implements a version switch
using the existing upgrade receipt and canonical current pointer. Both
product runtime services are quiesced (unlike the same-release API-only
profile transition), current changes atomically, and the target BASE
runtime starts. No migration unit, database restore, package transition,
unit replacement, configuration rewrite or optional activation is
available in this operation. Each effect has a durable intent and an
independently verified postcondition. An explicitly confirmed recovery
may complete only the observed prefix; an explicitly confirmed reversal
of an interrupted forward operation restores the source pointer and BASE
runtime without restoring data. A committed upgrade is not overwritten
to simulate a later rollback.

The six optional tables are fingerprinted by primary-key-ordered,
bounded-memory streaming in one PostgreSQL repeatable-read read-only
snapshot. The exact catalog, role, OID, revision and schema are checked
in that snapshot. Only a SHA-256 digest leaves the process. The switch
requires equal fingerprints and exact owned resources at its observation
boundaries; an unexpected grant-state change refuses completion or
reversal rather than restoring a historic database. The isolated
restricted-role PostgreSQL fixture checks fingerprint stability after
connection recreation and detection of a fixture grant-generation change.

A terminal projection distinguishes the current release admission from
the original ownership admission and preserves the immutable source
configuration and profile-history receipts. It provides no optional
activation authority. The first terminal release bridge is connected to profile admission and
ownership below. Subsequent upgrades, explicit post-commit rollback and
retained reinstall remain to be connected. The public installer
gate remains closed; isolated pointer/service-model tests do not prove
real signed optional systemd switching.


### First cross-release profile lineage

The concrete host adapter now derives effective admission from the first
canonical terminal MCP release event (committed switch or verified
interrupted reversal). The original protected configuration receipt and
file inode remain bound to their original ownership admission. The
effective release must independently pass signed preparation, catalog,
configuration, and original resource checks. Both BASE and optional
unit bytes must be identical; a changed optional drop-in is refused
during preparation, readback, switch and effective profile admission.

The first profile plan in the new release epoch carries the exact
terminal upgrade receipt digest. The profile history reader resolves
that digest through the canonical upgrade history and compares the
complete preceding profile chain, terminal disabled profile and resource
projection, and source/effective admissions. It does not relabel or
rewrite archived profile or original installation records. Subsequent
same-epoch API-only transitions keep the bridge reference and enforce
the existing Scheduler continuity checks. The source snapshot can
project the new release admission separately from the original owner for
future compatible-release preparation, including when no profile
transition has yet occurred in the new epoch.

Private tests exercise enable/disable after a committed switch and an
interrupted switch restored to source, with and without prior profile
history, using real owned files and a simulated systemd manager. Missing
or changed release lineage, changed optional unit bytes, and replacement
configuration publication refuse. The public operator gate remains
closed. This is not real optional service qualification, a multiple
release host adapter, post-commit rollback execution or retained
reinstall admission.

### Product-outcome qualification priority

The required MCP-01 through MCP-10 product outcomes take precedence over
further speculative multi-release profile-history expansion. The explicit
hosted `mcp-product` scenario in the existing native qualification workflow
rebuilds the exact frontend and Rust wheel, stages the complete hash-locked
optional runtime, and runs the eleven listener, SDK configuration
and reviewed product-effect scenarios in a new isolated PostgreSQL 16
cluster with a restricted test owner. Real loopback HTTPS uses the native
nginx renderer and validates the certificate. The listener verifies
six-table grant fingerprints across disable/re-enable and revocation
restart. Product journeys cover actual discovery, configuration, selected
pipeline, test delivery, Run Now, scheduler, cursor, raw/normalized
receivers and independently reviewed effects. Two additional actual OAuth
wire cases cover normal login and MFA, SDK catalog/diagnostics, grant
refresh and revocation. The cursor case must recover from rejected
upstream data with no rejected-batch delivery or checkpoint change, and
prove the next twelve independently received records. The scalar rollback
case must preserve a real checkpoint and reject stale retry. All thirteen
named tests must pass, with no skip or missing case. The credential TCP
journey additionally exercises actual HTTP 503 and a refused TCP
connection on the same privately owned port, checks redacted runtime
logs through a fresh authenticated local MCP host, preserves the complete
checkpoint on failure, and independently observes all recovery records.
No production egress or credential change is involved. Only sanitized case outcomes are
reported. No signed optional bundle is built or admitted by this scenario,
no installed host or public write effect is enabled, and neither external
AI-client acceptance nor the formal browser/user gates are inferred.
Keep existing strict artifact admission and original owner-designated
browser verification lane unchanged.

The optional manual `mcp_handoff_observation` input accepts only the two
SHA-256 values from an independently observed GET of the fixed public
JSONPlaceholder `/posts` fixture: wire bytes and canonical JSON (sorted
keys, compact separators, ASCII). The AI client must independently
observe the public documentation and Link response; the input is metadata,
not attestation or egress authority. The hosted fixture uses the existing
private restricted catalog and adds the exact live handoff case (14 cases
required). Control independently resolves and fetches the fixed target,
compares the canonical content, executes the existing reviewed one-shot
journey and observes 100 distinct events and a durable checkpoint. Default
runs remain offline for product requests. No arbitrary URL, token, remote
command, external receiver or recurring policy may be supplied. A live
fixture PASS does not qualify external AI clients or signed installation.
