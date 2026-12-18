# Air-gapped offline installation

> **Production install path is changing (2026-12-12).** The Docker production install described here is frozen: it keeps working and stays compatible, but receives no new development (security fixes only). The native, systemd-managed install for Ubuntu 24.04 LTS is designed in [Native Linux Install](../architecture/native-linux-install.md) and is pending implementation. Docker remains the development and CI test infrastructure.

Build and transfer an offline reinstall package for production hosts without internet access.

## Build (connected development system)

```bash
./scripts/build-offline-package.sh
```

Outputs:

- `offline-release/` — exploded package
- `offline-release-<version>.tar.gz` — transport archive
- `offline-release-<version>.tar.gz.sha256` — checksum

Options:

| Variable | Purpose |
|----------|---------|
| `GDC_OFFLINE_SKIP_BUILD=1` | Repackage existing `:offline` images without rebuilding |
| `GDC_OFFLINE_IMAGE_TAG` | Image tag (default: `offline`) |
| `GDC_OFFLINE_SKIP_DOCKER_DEBS=1` | Skip downloading Docker `.deb` bundle |
| `GDC_OFFLINE_OUTPUT_DIR` | Output directory (default: `./offline-release`) |

The build downloads Docker Engine `.deb` files into `packages/docker/debs/` (Ubuntu 24.04).

The API image already contains the compiled Rust data plane, so the air-gapped host needs no Rust toolchain or Python package index. The package records the installed wheel checksum in `checksums/DATAPLANE-WHEEL.SHA256SUMS` and the third-party Rust crate licenses in `licenses/THIRD_PARTY_RUST_CRATES.json` (both covered by `checksums/SHA256SUMS`).

Operator validation checklist: `docs/deployment/offline-install-validation.md` (also copied into the offline package under `docs/`).

## Install (air-gapped production host)

See `offline-release/README-OFFLINE-INSTALL.md` inside the package after extraction.

Quick sequence:

```bash
tar -xzf offline-release-*.tar.gz
cd offline-release
sudo scripts/install-docker-offline.sh   # when Docker is not installed
# Only for an approved fresh reinstall that intentionally deletes existing data:
# scripts/reset-production-data.sh   # interactive YES; no backup is created
scripts/install-offline.sh            # keeps existing DB volumes by default
checks/verify-install.sh
```

## Stack definition

Production offline installs use `deploy/docker-compose.offline.yml` (copied to `configs/` in the package):

- Pre-loaded images only (`pull_policy: never`)
- No dev-validation fixtures
- `APP_ENV=production`, `ENABLE_DEV_VALIDATION_LAB=false`

## Related docs

- `docs/deployment/install-guide.md` — online install (`scripts/release/install.sh`)
- `docs/deployment/upgrade-guide.md` — in-place upgrade with backup
