# Native installer verification

## PostgreSQL non-superuser migration

Run on the supported Linux host as an unprivileged development user with a
CPython 3.12 runtime venv and native PostgreSQL 16 binaries:

```bash
bash e2e/native-install/run-pg-nonsuperuser.sh \
  --venv /path/to/venv --pg-bin /path/to/postgresql/16/bin \
  --evidence /path/to/new-private-evidence --port 55792
```

The runner creates its own private cluster, binds loopback only, uses a peer
admin and a random SCRAM password for a restricted application role, and uses
only the allowlisted gdc_e2e_test/gdc_pytest fixture catalogs. It never connects
to an operator catalog. Positive and negative migration controls prove that
pre-creating pg_stat_statements is necessary and sufficient for the existing
Alembic graph. The read-only external admission probe additionally checks fresh,
missing-extension, nonempty, matching-reuse and mismatched-reuse cases.

Evidence includes migration logs, a JSON report and shutdown status. The
runner removes its own cluster after stopping it; it retains the cluster if
shutdown fails. This does not qualify actual package installation,
pg_createcluster, systemd lifecycle, or production deployment.
