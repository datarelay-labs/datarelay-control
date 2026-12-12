# Native HTTPS reverse proxy

Follow [native deployment contract](native-linux-contract.md) and [spec 021](../../specs/021-https-reverse-proxy/spec.md). Native deployment integration is pending qualification.

Nginx is the browser entrypoint and serves the built frontend, forwarding API requests to the local FastAPI listener. PostgreSQL and the API must not be publicly exposed. Provision PEM certificate/key files with restricted permissions. Set trusted proxy hosts explicitly; trust forwarded headers only from the configured proxy. Use production authentication and unique secrets.

Admin HTTPS settings retain their existing API semantics: persist settings, write the configured PEM/config paths and optionally call the authenticated reload hook. When the hook is not configured, an authorized operator validates Nginx configuration and reloads the native service. Do not enable redirect until the TLS endpoint is healthy; preserve HTTP fallback on reload failure as specified.

For qualification, verify native service ownership and write permissions, valid and invalid PEM handling, config validation, reload, HTTP/HTTPS reachability, redirect, fallback, forwarded protocol, authentication and reboot persistence. Never expose an arbitrary privileged reload command to the API. Native reload integration must be implemented and tested before claiming supported automated operation.
