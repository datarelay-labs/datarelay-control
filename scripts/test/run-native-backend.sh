#!/usr/bin/env bash
# Hosted native backend-focused validation, independent of any developer/lab DB.
set -Eeuo pipefail
umask 077
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
[[ $# == 3 ]] || { echo "Usage: $0 PYTHON PG_BIN NEW_EVIDENCE" >&2; exit 2; }
PY="$1" PG_BIN="$2" EVIDENCE="$3"
[[ "$(id -u)" != 0 && "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${GITHUB_REPOSITORY:-}" == datarelay-labs/datarelay-control && "${GITHUB_SHA:-}" =~ ^[0-9a-f]{40}$ && "$(git rev-parse HEAD)" == "$GITHUB_SHA" && -z "$(git status --porcelain)" ]] || { echo "Requires clean exact-commit unprivileged hosted qualification" >&2; exit 2; }
[[ -x "$PY" && -x "$PG_BIN/initdb" && -x "$PG_BIN/pg_ctl" && -x "$PG_BIN/psql" && "$("$PG_BIN/initdb" --version)" == *" 16."* ]] || { echo "Native CPython and PostgreSQL 16 required" >&2; exit 2; }
PORT=55796
[[ -z "$(ss -Hltn "sport = :$PORT")" ]] || { echo "Private fixture port occupied" >&2; exit 3; }
mkdir -m 700 -- "$EVIDENCE"
EVIDENCE="$(realpath "$EVIDENCE")"
WORK="$(mktemp -d /tmp/drc-backend.XXXXXX)"
cleanup() {
    local rc=$?
    trap - EXIT
    if [[ -f "$WORK/data/postmaster.pid" ]]; then
        if ! "$PG_BIN/pg_ctl" -D "$WORK/data" -m fast -w stop >> "$EVIDENCE/postgres.log" 2>&1; then
            echo "Private fixture shutdown failed; owned fixture retained" >&2
            exit 1
        fi
    fi
    rm -r -- "$WORK"
    printf '%s\n' "$rc" > "$EVIDENCE/exit-status"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# Do not inherit a libpq endpoint, service, or credential from the caller.
for name in $(compgen -e); do
    case "$name" in PG*) unset "$name";; esac
done
unset TEST_METRIC_ONTOLOGY PYTEST_ADDOPTS PYTEST_PLUGINS
mkdir -m 700 "$WORK/socket" "$WORK/stream-locks"
# Legacy schema-reset tests require extension creation after DROP SCHEMA.
# The superuser is confined to this new private test-only cluster, not the
# product installation, whose separate restricted-role proof is unchanged.
"$PY" -c 'import secrets; print(secrets.token_hex(32))' > "$WORK/password"
"$PG_BIN/initdb" -D "$WORK/data" -U gdc --auth=scram-sha-256 --pwfile="$WORK/password" -E UTF8 --locale=C.UTF-8 > "$EVIDENCE/initdb.log" 2>&1
cat "$ROOT/packaging/native/postgres/drcontrol.conf" >> "$WORK/data/postgresql.conf"
printf '%s\n' 'local all gdc scram-sha-256' 'host gdc_pytest gdc 127.0.0.1/32 scram-sha-256' > "$WORK/data/pg_hba.conf"
"$PG_BIN/pg_ctl" -D "$WORK/data" -l "$EVIDENCE/postgres.log" -o "-p $PORT -c unix_socket_directories=$WORK/socket -c unix_socket_permissions=0700" -w start
export PGPASSWORD="$(cat "$WORK/password")"
rm -- "$WORK/password"
PSQL=("$PG_BIN/psql" -X -A -t -v ON_ERROR_STOP=1 -h "$WORK/socket" -p "$PORT" -U gdc -d postgres)
[[ "$("${PSQL[@]}" -c 'SHOW data_directory')" == "$WORK/data" && "$("${PSQL[@]}" -c "SELECT count(*) FROM pg_database WHERE datname NOT IN ('postgres','template0','template1')")" == 0 ]] || { echo "Owned empty fixture admission failed" >&2; exit 3; }
"${PSQL[@]}" -c 'CREATE DATABASE gdc_pytest OWNER gdc' >/dev/null
export TEST_DATABASE_URL="postgresql://gdc:$PGPASSWORD@127.0.0.1:$PORT/gdc_pytest"
export DATABASE_URL="$TEST_DATABASE_URL"
unset PGPASSWORD
export APP_ENV=development ENABLE_DEV_VALIDATION_LAB=false GDC_NATIVE_TEST_ONLY=1
export GDC_STREAM_RUN_LOCK_DIR="$WORK/stream-locks"
export PYTHONDONTWRITEBYTECODE=1
# Existing focused suite selection; optional services are not substituted by
# mocks. Report skips separately, never as full external-fixture acceptance.
set +e
"$PY" -m pytest -m 'not wiremock_integration' --tb=short -q -p no:cacheprovider --junitxml="$EVIDENCE/junit.xml" > "$EVIDENCE/pytest-private.log" 2>&1
rc=$?
set -e
"$PY" "$ROOT/scripts/test/native-backend-report.py" "$EVIDENCE/junit.xml" "$rc"
exit "$rc"
