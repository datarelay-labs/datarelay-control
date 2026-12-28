# Native Runtime E2E

End-to-end check of the product exactly as customers run it: Native Linux, a Python
virtualenv with the product requirements and the `datarelay-dataplane` wheel (Rust
data plane, PyO3), a native PostgreSQL cluster.

One run starts, as the invoking user and on loopback only:

- a throwaway PostgreSQL cluster (`initdb` / `pg_ctl`), `alembic upgrade head` and the
  platform admin bootstrap;
- the API (`uvicorn app.main:app --workers 2`) and the standalone scheduler
  (`python -m app.scheduler.standalone`);
- stdlib fixtures (`fixtures.py`): a mock HTTP source, a webhook receiver and syslog
  TCP / UDP / TLS listeners that record every received byte.

`driver.py` then configures, through the public API only, one Stream -> five Routes
-> five Destinations, starts the Stream, lets the scheduler poll the source until the
checkpoint has walked the whole dataset, stops it and verifies what reached the wire.

## What it verifies

The dataset (`dataset.py`, 23 events in 5 pages, one duplicated event) stresses the
data-plane boundary: integers above 2^53 and 2^64, negative big integers, float text
forms (`1e-07`, `1.5e+300`, `-0.0`, `100.0`), nulls, nested arrays, Hangul / emoji,
JSON escapes and control characters, internal `__` keys and sensitive values.

| Route | Transform | Destination |
|-------|-----------|-------------|
| A | stream JSONPath mapping (+ unmapped pass-through, where sensitive fields are protected automatically) and enrichment | webhook, one event per POST |
| B | route mapping with regex + JSONata field transforms, rule enrichment (calculated, conditional, lookup, JSONata, regex), protection (partial / full mask, hash, drop) and classification rules | webhook, `BATCH_JSON_ARRAY` of 3 |
| C | full-event JSONata mapping | syslog TCP with a custom message prefix template |
| D | inherited, hash + full-mask protection | syslog UDP, default prefix |
| E | inherited | syslog TLS (strict CA verification), RFC 5424 / RFC 5425 octet counting |

Checks (`report.json`, exit code 0 only when all pass):

- every delivered message is byte-identical to the independent expected model
  (`expected.py`, stdlib only, no product imports); for Route E the RFC 5424
  TIMESTAMP is the only byte excluded;
- each of the 23 events is delivered exactly once per Route (dedup, no loss, no
  duplicates); wire framing (newlines, datagrams, octet counts) is intact;
- source paging followed the checkpoint (`after_seq` 0, 5, 10, 15, 20, 23) with Bearer
  auth, and the checkpoint ends at the last event;
- raw sensitive values never reach protected Routes and stay intact on unprotected
  ones; classification levels per Route;
- `delivery_logs` hold `route_send_success` for every Route, `run_complete`, and no
  failure stage; the runtime metrics and logs APIs report the deliveries.

The independent expected model enforces E-118: dedup and source cursor
bookkeeping remain internal and must not reach any destination. Each Route
also receives an explicit decoded root-key check, in addition to the full
byte comparison. Batch classification from shared findings and the existing
scheduler-driven empty `{{stream.name}}` prefix are modelled separately.
Older pre-E-118 captures are not wire-compatible comparison baselines.

## Prerequisites

- Linux, CPython >= 3.12, `openssl`, `curl`;
- PostgreSQL >= 14 server binaries (`initdb`, `pg_ctl`, `postgres`); no running server
  is needed;
- a virtualenv with the product installed the customer way, e.g.

  ```bash
  python3 -m venv /path/to/venv
  /path/to/venv/bin/pip install -r requirements.txt   # builds ./native/crates/drc-py (Rust toolchain)
  # or, with a prebuilt wheel (scripts/native/build-wheel.sh):
  #   pip install <requirements without ./native/crates/drc-py> dist/datarelay_dataplane-*.whl
  ```

## Running

```bash
e2e/native-runtime/run-native-runtime-e2e.sh --venv /path/to/venv --pg-bin /usr/lib/postgresql/16/bin
```

Options: `--app-root DIR` (product tree to run, default this checkout), `--evidence DIR`
(default `e2e/reports/native-runtime/<run-id>`), `--keep-pgdata`, `--compare-with DIR`.
`--venv` / `--pg-bin` default to `$NRE_VENV` / `$VIRTUAL_ENV` and `$NRE_PG_BIN` /
`pg_config --bindir`.

Ports (loopback, override with env): `NRE_PG_PORT=55790`, `NRE_API_PORT=28790`,
`NRE_SOURCE_PORT=28791`, `NRE_WEBHOOK_PORT=28792`, `NRE_TCP_PORT=28793`,
`NRE_UDP_PORT=28794`, `NRE_TLS_PORT=28795`. The script refuses to start when one is
in use. All secrets (JWT/encryption keys, admin passwords, hash salt) are generated per
run and never written to the evidence directory. The script stops every process it
started and deletes the throwaway cluster on exit.

Evidence: `report.json` (ids, checks, delivery log stage counts, metrics),
`capture/*.jsonl` (raw received bytes, base64), `logs/` (api, scheduler, postgres,
alembic), `runtime-identity.json` (which data plane the tree imported),
`run-meta.json`.

## Oracle comparison (optional)

The same scenario can be run against another product tree, typically the
pre-migration Python implementation in its own virtualenv, and every delivered message
compared byte-for-byte:

```bash
# 1. pre-migration tree (oracle)
NRE_PROTECTION_HASH_SALT=$SALT e2e/native-runtime/run-native-runtime-e2e.sh \
  --app-root /path/to/pre-migration-tree --venv /path/to/oracle-venv --pg-bin ... --evidence /tmp/nre-oracle
# 2. this tree, compared with the oracle run
NRE_PROTECTION_HASH_SALT=$SALT e2e/native-runtime/run-native-runtime-e2e.sh \
  --venv /path/to/venv --pg-bin ... --evidence /tmp/nre-rust --compare-with /tmp/nre-oracle
# or afterwards, standalone:
python3 -I e2e/native-runtime/compare.py /tmp/nre-oracle /tmp/nre-rust --json /tmp/compare.json
```

The comparison adds one check per Route plus one for the `delivery_logs` stage/route
counts; it is an extra check, the independent expected model stays the primary one.
Only the Route E RFC 5424 TIMESTAMP is normalised, and `sha256:` protection digests
only when the two runs used different salts (`NRE_PROTECTION_HASH_SALT` is test-only;
use a throwaway value).


## Installed native HTTPS attach (hosted qualification)

The Native Installer qualification workflow has a fixed
`functional-attach` scenario. On its freshly installed dedicated
disposable VM, the entrypoint is:

```bash
bash e2e/native-runtime/run-native-runtime-e2e.sh \
  --attach-url https://localhost:18443 \
  --attach-env /etc/datarelay-control/datarelay-control.env \
  --evidence /path/to/new-private-evidence
```

Attach requires hosted run identity, the exact clean checkout and
committed sealed installation, canonical protected env and certificate,
the dedicated test DB, and an empty connector/stream/route/destination
catalog. It rotates the disposable seed admin and creates the same
fixture resources through the public HTTPS API, so it is not a
production diagnostic. No new PostgreSQL, API or scheduler process
is started, and no migration or seed is run. Only loopback source and
destination fixtures are started and stopped. Certificate validation
is strict and the driver never uses proxy or redirect for attach.
Read-only database observations and the existing wire oracle remain
required. The existing API/scheduler process identities and lifecycle
receipts must be unchanged. The private evidence and test-only
destination CA remain on the disposable VM. The actual installed
scenario is a separate gate from its unit contracts.
