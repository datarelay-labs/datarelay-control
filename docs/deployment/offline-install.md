# Native air-gapped installation

**Status: native offline package implementation and validation pending.** See [native deployment contract](native-linux-contract.md).

A release must provide a versioned signed/checksummed bundle for the supported Linux distribution and architecture, including OS dependencies as needed, Python wheels (including the compiled data-plane extension when required), frontend assets, service definitions, configuration templates, migration scripts, license inventory and manifest.

On an isolated clean host, verify provenance and checksums before extracting; install the bundle without internet access, configure native PostgreSQL and Nginx, apply migrations, bootstrap the application, start services and verify authenticated delivery. Preserve existing state by default. Record the exact artifact and qualification evidence; no native offline support may be claimed until this procedure has passed.

See [offline validation](offline-install-validation.md).
