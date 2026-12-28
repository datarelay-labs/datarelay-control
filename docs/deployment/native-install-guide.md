# Native Linux installation guide

**Status: qualification candidate — read-only admission only.** Actual BASE installation has passed on disposable signed CI fixtures; public effectful commands and strict production release artifacts remain unqualified and unreleased. The public installer refuses a request without `--dry-run`. Do not invoke internal qualification dispatchers on an operator host.

This guide describes the active Ubuntu 24.04 LTS x86_64 deployment. See the [implementation contract](../architecture/native-linux-install.md) and [offline guide](native-offline-install.md).

## Prerequisites

- Ubuntu 24.04 LTS server, real systemd, system Python 3.12 and PostgreSQL 16.
- At least 5 GiB available on each filesystem hosting /opt and /var/lib. Allocate additional capacity for releases, application data and backups.
- The canonical /opt install parent must be a root-owned, non-symlink directory without group or other write permission. The dry run checks it; the product never automatically changes its permissions or ownership.
- Root authorization for host observation and lifecycle administration. Preserve existing databases and nginx sites. A candidate requires the complete signed bundle and independently authenticated publisher trust.
- Reserve separate HTTP/HTTPS/API/database listeners. Defaults: 18080, 18443, loopback API 18000, dedicated PostgreSQL 55433. A specific server name is required when sharing existing nginx listeners.

Run from the independently trusted native bootstrap checkout, not from an unverified extracted archive.

```bash native-e2e
bash scripts/native-install/preflight.sh
```

Set shell variables to the real bundle directory, trusted public key path, independently obtained SHA-256 of the public key's DER encoding, and publisher identity: BUNDLE, TRUSTED_KEY, PUBLISHER_PIN and PUBLISHER. Never accept a pin solely from the downloaded bundle.

```bash native-e2e
sudo bash scripts/native-install/install.sh --bundle "$BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER" --dry-run
```

For external PostgreSQL, plan the client-only package profile:

```bash native-e2e
sudo bash scripts/native-install/install.sh --bundle "$BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER" --database-mode external --dry-run
```

The dry run verifies the archive, signed inventories, platform, storage, package simulation and port admission. Its plan digest binds the observed inputs; it is not install authority. External dry run does not connect to the database. Before eventual activation, a DBA must provision an eligible restricted role and empty or explicitly admitted database with pg_stat_statements installed. A fresh installation must not overwrite an existing product root or retained lifecycle evidence.

## After a qualified installation

The dedicated cluster is 16/drcontrol, database and role datarelay_control. The application role must not be a superuser. Services are managed by datarelay-control.target, datarelay-control-api.service, datarelay-control-scheduler.service and the explicit migration and nginx apply units.

For an already installed, admitted candidate, set ORIGINAL_BUNDLE to the bundle that began the current install epoch. Use the same independently trusted publisher values. For an upgraded installation also set ACTIVE_BUNDLE to the exact currently active signed bundle and include the active-bundle option. External-mode observation additionally requires a root-owned, mode 0600, single-link regular file with the database URL; set DATABASE_URL_FILE and add --database-url-file "$DATABASE_URL_FILE". Do not put database credentials on the command line.

```bash native-e2e
sudo bash scripts/native-install/operator.sh status --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER"
```

```bash native-e2e
sudo bash scripts/native-install/operator.sh status --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER" --active-bundle "$ACTIVE_BUNDLE"
```

```bash native-e2e
sudo bash scripts/native-install/operator.sh status --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER" --database-url-file "$DATABASE_URL_FILE"
```

An exit 0 with ALREADY_INSTALLED verifies admission, not a new installation. Exit 6 means admission or recovery is required; preserve evidence and do not repeat an effect blindly. See [upgrade and rollback](native-upgrade-rollback.md), [backup and restore](native-backup-restore.md) and [HTTPS operations](native-nginx.md).

The default initial administrator must change its seed password after first sign-in. Never distribute seed credentials in logs or reports. Actual install commands remain unavailable until qualification and separate release approval.
