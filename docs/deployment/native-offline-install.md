# Native offline installation

**Status: qualification candidate — verification and dry run only.** Offline host activation is not released.

A complete bundle includes the release tree, hashed Python wheelhouse, Rust data-plane wheel, frontend dist, local Noble package repository, build identity, SBOM and inventories. Acquire an authorized signed product artifact and the independent trusted publisher key and pin before transferring it to the isolated host. Do not use CI fixture publisher keys for operational installation.

## Transfer verification

From the independently trusted bootstrap checkout, set ARCHIVE, MANIFEST, SIGNATURE, TRUSTED_KEY, PUBLISHER_PIN and PUBLISHER. Set STAGING to a nonexistent output directory under an existing private parent owned by the verifying operator. Do not extract or execute files before verification.

```bash native-e2e
bash scripts/native-install/verify-native-bundle.sh --archive "$ARCHIVE" --manifest "$MANIFEST" --signature "$SIGNATURE" --trusted-public-key "$TRUSTED_KEY" --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER" --out "$STAGING"
```

Verification checks the independently pinned Ed25519 public key, manifest, archive size and SHA-256, safe extraction and both inventories. PASS is private staging only; it does not authorize installation. Keep the original signed archive separate from staging.

Run the [native install dry run](native-install-guide.md) using the directory containing the original archive, manifest and signature. The package plan uses the bundle's local repository. It rejects removals/downgrades and respects the existing host state. Do not add public repositories or substitute unverified dependencies on the isolated host.

The qualification scenario must demonstrate actual install, upgrade and uninstall with measured zero non-loopback egress from installer processes and descendants. The scope is not a network isolation promise for independently started services. Previous disposable BASE offline qualification passed; current exact-candidate admission and operator release remain separate. See the [qualification ledger](https://github.com/datarelay-labs/datarelay-control/issues/354#issuecomment-7799109634). Operational bundles remain subject to strict component inventory and release approval. Disposable test-only artifacts are never operational releases.
