# Native HTTPS and nginx operations

**Status: qualification candidate.** The installed HTTPS path is implemented internally; actual HTTPS and independent nginx coexistence passed in prior disposable BASE installed-host qualification. Current exact-candidate and formal browser acceptance remain pending. This guide does not grant authority to change system networking.

Native admission reserves the configured ports (HTTP 18080, HTTPS 18443 by default) and uses loopback API port 18000. The product manages only /etc/nginx/conf.d/datarelay-control.conf, not unrelated sites. Existing occupied nginx ports require a specific nonconflicting server name and admission. The default certificate is bootstrap trust, not a publicly trusted certificate. Obtain the exact admitted public certificate through a trusted channel; never disable certificate verification.

The operator's network/HTTPS changes go through the product's existing authorization and native nginx apply protocol. The privileged helper validates the request, tests the generated configuration, and reloads only when safe; a failed configuration must preserve the previous valid configuration. Do not manually edit the generated drop-in or call the privileged apply helper to bypass the UI.

Regenerating the certificate in **Settings > HTTPS** is an ordinary operation. Backup, upgrade, repair and uninstall accept the regenerated pair as long as the key belongs to the certificate and both files keep their installed owner, mode and inode; the regenerated pair is what a configuration backup then contains. Rollback keeps the live certificate. Replacing the files by hand, or a key that does not belong to the certificate, is still refused. After the HTTPS listener is turned off, the lifecycle health check uses the loopback HTTP listener.

## Read-only observations after admitted installation

```bash
systemctl status datarelay-control-api.service datarelay-control-scheduler.service
```

```bash
sudo nginx -t
```

Set HTTPS_ORIGIN to the admitted HTTPS origin matching the certificate name and TLS_CA to the independently admitted public certificate path.

```bash
curl --fail --silent --show-error --cacert "$TLS_CA" "$HTTPS_ORIGIN/health/ready"
```

The ready response must report the expected exact build, ready database and route processing status. For user acceptance use the real installed browser surface and the [Browser Reconciliation](../BROWSER_FEATURE_SCENARIO_RECONCILIATION.md) and [Full User E2E](../FULL_USER_E2E_SCENARIOS.md) contracts, including the network settings flow. A machine preflight is not user acceptance. Preserve product and unrelated nginx evidence when investigating a failure.
