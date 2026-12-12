# Native Linux deployment and validation contract

**Authority:** Owner decision, 2026-12-12. Applies to production, customer installations, offline delivery, development, validation labs, and CI. This document defines the required target, not a claim that the implementation or qualification is complete.

## Required execution model

- Run the API, scheduler and other existing application processes directly on Linux under the OS service manager (systemd for installed services); do not introduce another runtime.
- Use an isolated Python virtual environment, a native PostgreSQL service or an explicitly configured reachable PostgreSQL endpoint, and an OS-installed Nginx reverse proxy serving the built frontend and forwarding to the loopback API. PostgreSQL is mandatory; no SQLite fallback. Local development may run Uvicorn and Vite directly.
- Production and customer runtime, packaging, development and all CI/test infrastructure must not depend on Docker, Compose, container images, registries or a container daemon. No exception for PostgreSQL or test fixtures. Do not add or document a parallel deployment option.
- Preserve the existing Stream/Route runtime, checkpoint-after-delivery semantics, authentication, encryption, RBAC, data and migration history.

## Installation and packaging requirements (implementation pending)

A versioned native release must include the application, dependency artifacts, frontend build, service definitions, configuration templates, migration tooling, and integrity/license evidence. On fresh installation, provision the OS dependencies and PostgreSQL, create a restricted application account and protected configuration, install the application, run migrations and first-install admin bootstrap, start services and verify authenticated health and actual delivery. Production must use unique secrets, authentication and TLS. No fixture services or development validation data in production.

Offline delivery must include all required artifacts and dependency packages for the supported OS, Python ABI and architecture, with a verifiable manifest and no network access during installation. Build-time toolchains must not be required on customer hosts. Upgrades must be backup-first, preserve data/configuration, validate migrations, and provide a verified rollback/recovery path.

## Development and CI requirements

- Run source builds and pytest on the host in a dedicated environment; build the frontend with Node and the repository's package lock.
- Provision PostgreSQL and fixture services as ordinary host processes or explicitly isolated test VMs. Use independent data directories, loopback ports and credentials, never the operator database. Test catalogs remain the existing allowlisted `gdc_pytest` / `gdc_e2e_test` only.
- WireMock, MinIO, SQL targets, SSH/SFTP, HTTP echo and TCP/UDP collectors must exercise the same existing scenario contracts. Preserve the 5–20 EPS visible validation invariant, all required browser gates, failure injection and checkpoint/delivery assertions.
- For the Rust data plane transition, require pinned Rust workspace fmt/clippy/tests, maturin wheel build, clean Python environment installation/import, license/hash verification and native runtime integration/E2E. Verify the exact wheel is present and actually used in the installed service; no Python fallback for a mandatory extension.
- Require fresh native installation, restart/reboot, upgrade, offline installation and recovery qualification on the same release candidate. Do not count earlier infrastructure-specific results as native qualification.

## Current transition status

The existing repository has legacy release, bootstrap, lab and CI automation that is incompatible with this decision. Native release installers, service units, offline packaging and fixture/CI migration must be implemented and qualified before claiming the native installation or full regression is supported. Do not run the incompatible entrypoints as a substitute or silently skip their required scenarios. The historical implementation and test evidence are recoverable from Git. Existing running systems and persistent data must not be removed or modified by documentation changes.
