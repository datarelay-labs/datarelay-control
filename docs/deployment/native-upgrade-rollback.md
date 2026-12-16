# Native upgrade, rollback and removal

**Status: qualification candidate — read-only planning only.** Public lifecycle mutation is disabled. The operations below are observations, not an authorization to execute the corresponding effect.

Use the trusted bootstrap and publisher variables described in the [install guide](native-install-guide.md). ORIGINAL_BUNDLE identifies the beginning of the current install epoch, ACTIVE_BUNDLE the exact active successor (if upgraded), TARGET_BUNDLE the exact rollback target when different from the original. In external mode add the protected database URL file option to each operation. Keep the original, successor and rollback bundle bytes and receipts.

## Observe history and rollback admission

```bash native-e2e
sudo bash scripts/native-install/operator.sh history --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER"
```

```bash native-e2e
sudo bash scripts/native-install/operator.sh rollback-plan --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER" --active-bundle "$ACTIVE_BUNDLE" --target-bundle "$TARGET_BUNDLE"
```

For a rollback to the original release, omit target-bundle. A specific rollback receipt may be selected with --receipt using a basename only. External mode requires an explicit DBA handoff plan (add --external-dba and the protected URL file). Never execute the handoff automatically.

The intended qualified upgrade stages a verified successor without changing the active release, checks packages, quiesces writers, takes an authenticated pre-upgrade backup, then switches and verifies the new release. After a possible migration, automatic destructive reversal is prohibited. Exit 5 denotes verified reversal before uncertain database effects; exit 6 preserves uncertain intent and requires explicit recovery. A rollback restores the selected backup point and may lose later writes; writer exclusion and explicit approval are essential.

## Uncertain upgrade

Set RECEIPT_SHA256 to the exact digest of the current protected upgrade receipt, obtained via the authorized evidence procedure.

```bash native-e2e
sudo bash scripts/native-install/operator.sh recovery-plan --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER" --expected-receipt-sha256 "$RECEIPT_SHA256"
```

Recovery is a sequence: review exact plan; capture safety backup; explicit database restore; complete remaining resource recovery; verify the original release and data. Do not manually switch current, delete receipts, rerun migration, or infer success from a service restart.

## Keep-data uninstall, retained reinstall and purge

```bash native-e2e
sudo bash scripts/native-install/operator.sh uninstall-plan --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER"
```

```bash native-e2e
sudo bash scripts/native-install/operator.sh uninstall-plan --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER" --active-bundle "$ACTIVE_BUNDLE"
```

```bash native-e2e
sudo bash scripts/native-install/operator.sh uninstall-status --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER"
```

```bash native-e2e
sudo bash scripts/native-install/operator.sh retained-reinstall-plan --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER"
```

```bash native-e2e
sudo bash scripts/native-install/operator.sh retained-reinstall-status --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER"
```

```bash native-e2e
sudo bash scripts/native-install/operator.sh purge-plan --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER"
```

```bash native-e2e
sudo bash scripts/native-install/operator.sh purge-status --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER"
```

Use only the operation appropriate to the observed lifecycle phase; after a completed uninstall, use its retained evidence rather than assuming an active root still exists. When the retained release is an upgraded version, supply its exact active bundle to retained-reinstall-plan. Historical status does not attest current absence of resources.

Keep-data uninstall retains the database, account, configuration, backups and historical evidence. Retained reinstall must reuse that database and original credentials; it is never a fresh install or seed. Purge is separate, requires explicit hostname confirmation and writer exclusion, and removes only receipt-bound dedicated resources. Shared OS packages are retained. External database deletion is never automated. The protected evidence directory /opt/.datarelay-control-uninstall is retained until a separately verified archive operation; do not remove it to force a fresh install. Actual effectful commands are not published as executable procedures in this candidate.
