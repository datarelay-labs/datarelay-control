# Continuous E2E Lab

Long-lived, curated operational profile for Dashboard / Streams / Routes /
Destinations visibility. **Not** a substitute for the 332 scenario matrix or
the Full Cross-Product suite.

## Purpose separation

| Mode | Scope | Lifecycle |
|------|-------|-----------|
| Regression / Release | 332 matrix + release gates | ephemeral create → test → cleanup |
| Continuous Lab (this) | 8–15 representative streams | ensure → keep alive → reset state → reuse |
| Real Application E2E | live SaaS when credentials present | on-demand; see `e2e/real-apps/` |
| Local coverage expansion | shared business dataset / WireMock stateful | on-demand scripts under `e2e/lab` |

## Ownership

- Ownership tag: `continuous-e2e-lab`
- Name prefix: `[CONTINUOUS E2E]`
- Ordinary Full E2E cleanup (`full-e2e-lab`) **never** deletes these resources
- Explicit teardown: `npm run continuous:teardown`

## Quick start — continuous lab

```bash
cd e2e && npm run continuous:validate

GDC_E2E_API_BASE_URL=http://127.0.0.1:8000 \
GDC_CONTINUOUS_LIVE_ENSURE=1 \
  npm run continuous:ensure

npm run continuous:reset
GDC_CONTINUOUS_LIVE_ENSURE=1 npm run continuous:teardown -- --live
```

## Local coverage expansion (no external SaaS)

```bash
cd e2e

# Local real-auth harnesses (run on the host)
python3 real-apps/frappe/frappe_session_lab.py &
python3 real-apps/wordpress/wordpress_basic_lab.py &

# Offline dataset / WireMock stateful checks
npm run lab:local-coverage:test
```

### Reset / teardown

```bash
npm run continuous:reset
# platform continuous resources:
GDC_CONTINUOUS_LIVE_ENSURE=1 npm run continuous:teardown -- --live
```

## Resource limits

See `profile.yaml` → `resource_limits` and `retention.yaml`.

| Service | Lifecycle | Observed memory |
|---------|-----------|-----------------|
| Frappe harness | continuous | ~17MiB / 128MiB |
| WordPress harness | continuous | ~17MiB / 128MiB |

## Related

- Business data: `e2e/lab/business-data/README.md`
- PocketBase decision: `e2e/lab/POCKETBASE_DECISION.md` → **REJECT_REDUNDANT**
- Real SaaS candidates (out of this phase): `e2e/real-apps/candidates.yaml`
