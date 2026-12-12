# Native offline installation validation

**Pending implementation and exact-candidate qualification.** Follow [native deployment contract](native-linux-contract.md).

- Verify bundle signature, hashes, versions, licenses, target OS/architecture and dependency closure before installation.
- Use a clean isolated host with outbound networking unavailable. Install all required dependencies from the bundle, with no network downloads or build toolchain required on the target.
- Verify native service identities, protected configuration, database revision, TLS, authentication and health.
- Verify the exact native extension loads, when required, and a real stream delivers events with correct checkpoints.
- Restart/reboot and confirm persistence. Repeat with an existing configuration and database; verify backup-first upgrade and a tested recovery path.
- Record artifact digests, commands, service status, logs, results and failures. Do not infer PASS from a previous installation mechanism.
