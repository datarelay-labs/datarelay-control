# Native release checklist

See [native deployment contract](native-linux-contract.md), [production checklist](../release/production-checklist.md), and the existing exact-candidate Engineering System gates.

- Confirm version, immutable source revision, supported OS/architecture/Python, release manifest, checksums and license inventory.
- Build and test native artifacts; when applicable verify Rust workspace, wheel import and installed runtime integration.
- Qualify clean installation, native services, TLS/authentication, real delivery and checkpoint persistence.
- Qualify offline installation, backup-first upgrade, isolated restore and rollback.
- Run all required deterministic, browser reconciliation and Full User E2E gates on the same candidate; retain actual evidence.
- Do not publish or authorize release until required gates pass and the owner authorizes release.

Native release automation and qualification are pending; historical release evidence does not satisfy these gates.
