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
