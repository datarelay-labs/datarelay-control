#!/usr/bin/env bash
# Hosted native backend-focused validation, independent of any developer/lab DB.
set -Eeuo pipefail
umask 077
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
[[ $# == 3 || $# == 4 || $# == 5 ]] || { echo "Usage: $0 PYTHON PG_BIN NEW_EVIDENCE [focused|smoke|regression|source|runtime|full] [release-contract]" >&2; exit 2; }
PY="$1" PG_BIN="$2" EVIDENCE="$3" MODE="${4:-focused}"
case "$MODE" in focused|smoke|regression|source|runtime|full) ;; *) exit 2;; esac
# Normal PR/manual CI still binds GITHUB_SHA. The canonical reusable release
# workflow checks out EXPECTED_SHA separately from its dispatch source.
# Accept that exact SHA only in the explicit, already-authorized hosted lane.
AUTHORITY="${5:-ci}"
source "$ROOT/scripts/test/native-release-context.sh"
case "$AUTHORITY" in
    ci) ADMITTED_SHA="${GITHUB_SHA:-}";;
    release-contract)
        [[ "$MODE" == full || "$MODE" == smoke || "$MODE" == regression ]] && native_release_context qualify || exit 2
        ADMITTED_SHA="$EXPECTED_SHA";;
    *) exit 2;;
esac
[[ "$(id -u)" != 0 && "${RUNNER_ENVIRONMENT:-}" == github-hosted && "${GITHUB_REPOSITORY:-}" == datarelay-labs/datarelay-control && "$ADMITTED_SHA" =~ ^[0-9a-f]{40}$ && "$(git rev-parse HEAD)" == "$ADMITTED_SHA" && -z "$(git status --porcelain)" ]] || { echo "Requires clean exact-commit unprivileged hosted qualification" >&2; exit 2; }
# The hosted pull_request checkout may be a synthetic merge commit. Record
# the actual admitted commit and tree, not the run's displayed PR head.
CHECKOUT_SHA="$(git rev-parse HEAD)"
CHECKOUT_TREE="$(git rev-parse 'HEAD^{tree}')"
readonly CHECKOUT_SHA CHECKOUT_TREE
[[ "$CHECKOUT_SHA" == "$ADMITTED_SHA" && "$CHECKOUT_TREE" =~ ^[0-9a-f]{40}$ ]] || exit 2
printf 'NATIVE_BACKEND_CHECKOUT=%s\nNATIVE_BACKEND_TREE=%s\n' "$CHECKOUT_SHA" "$CHECKOUT_TREE"
[[ -x "$PY" && -x "$PG_BIN/initdb" && -x "$PG_BIN/pg_ctl" && -x "$PG_BIN/psql" && "$("$PG_BIN/initdb" --version)" == *" 16."* ]] || { echo "Native CPython and PostgreSQL 16 required" >&2; exit 2; }
# Use the existing pytest-only catalog port admitted by visible seed safety.
PORT=55441
WIREMOCK_PORT=28080
WIREMOCK_PID=""
MINIO_PID="" SFTP_PID=""
[[ -z "$(ss -Hltn "sport = :$PORT")" ]] || { echo "Private fixture port occupied" >&2; exit 3; }
if [[ "$MODE" != focused ]]; then
    command -v java >/dev/null
    [[ -z "$(ss -Hltn "sport = :$WIREMOCK_PORT")" ]] || { echo "HTTP fixture port occupied" >&2; exit 3; }
fi
mkdir -m 700 -- "$EVIDENCE"
EVIDENCE="$(realpath "$EVIDENCE")"
WORK="$(mktemp -d /tmp/drc-backend.XXXXXX)"
cleanup() {
    local rc=$?
    trap - EXIT
    for pid in "$MINIO_PID" "$SFTP_PID"; do
        if [[ -n "$pid" ]]; then kill -TERM "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; fi
    done
    local stop_failed=0
    if [[ -f "$WORK/query-data/postmaster.pid" ]]; then
        "$PG_BIN/pg_ctl" -D "$WORK/query-data" -m fast -w stop >> "$EVIDENCE/query-postgres.log" 2>&1 || stop_failed=1
    fi
    if [[ -n "$WIREMOCK_PID" ]]; then
        kill -TERM "$WIREMOCK_PID" 2>/dev/null || true
        wait "$WIREMOCK_PID" 2>/dev/null || true
    fi
    if [[ -f "$WORK/data/postmaster.pid" ]]; then
        if ! "$PG_BIN/pg_ctl" -D "$WORK/data" -m fast -w stop >> "$EVIDENCE/postgres.log" 2>&1; then
            stop_failed=1
        fi
    fi
    if [[ "$stop_failed" != 0 ]]; then
        echo "Private fixture shutdown failed; owned fixture retained" >&2
        printf '1\n' > "$EVIDENCE/exit-status"
        exit 1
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
# Same existing WireMock release and fixtures as the historical CI, with
# native JVM execution instead of a container. Do not trust a mutable hash.
if [[ "$MODE" != focused ]]; then
    WIREMOCK_SHA256=723a880d50d3b0a145af0df07e578c2cb85e77feb2231e6991c9a1366926912c
    curl --fail --silent --show-error --proto '=https' --max-time 120 --retry 5 --retry-delay 20 \
        https://repo.maven.apache.org/maven2/org/wiremock/wiremock-standalone/3.9.1/wiremock-standalone-3.9.1.jar \
        -o "$WORK/wiremock.jar"
    printf '%s  %s\n' "$WIREMOCK_SHA256" "$WORK/wiremock.jar" | sha256sum -c -
    mkdir -m 700 "$WORK/wiremock"
    cp -R tests/wiremock/mappings tests/wiremock/__files "$WORK/wiremock/"
    java -jar "$WORK/wiremock.jar" --bind-address 127.0.0.1 --port "$WIREMOCK_PORT" \
        --root-dir "$WORK/wiremock" > "$EVIDENCE/wiremock-private.log" 2>&1 &
    WIREMOCK_PID=$!
    export WIREMOCK_BASE_URL="http://127.0.0.1:$WIREMOCK_PORT"
    ready=0
    for _ in $(seq 1 40); do
        kill -0 "$WIREMOCK_PID" 2>/dev/null || break
        if curl --noproxy '*' -fsS --max-time 2 "$WIREMOCK_BASE_URL/__admin/mappings" >/dev/null; then ready=1; break; fi
        sleep 1
    done
    [[ "$ready" == 1 ]] && kill -0 "$WIREMOCK_PID" 2>/dev/null || { echo "Owned WireMock fixture not ready" >&2; exit 3; }
fi
if [[ "$MODE" == source || "$MODE" == runtime || "$MODE" == full ]]; then
    source "$ROOT/scripts/test/native-source-fixtures.sh"
    start_native_sources
    echo "Owned native source fixtures ready"
    "$PY" -m alembic upgrade head > "$EVIDENCE/migration-private.log" 2>&1 || { echo "Native fixture migration failed" >&2; exit 1; }
fi
case "$MODE" in
    source) selection=(-m source_e2e tests/test_source_adapter_e2e.py);;
    runtime) selection=(-m e2e_runtime tests/test_external_runtime_e2e.py);;
    full) selection=(tests/);;
    focused) selection=(-m 'not wiremock_integration');;
    smoke) selection=(-m e2e_smoke -x tests/test_wiremock_template_e2e.py tests/test_e2e_syslog_delivery.py);;
    regression) selection=(-m e2e_regression tests/test_wiremock_template_e2e.py tests/test_e2e_regression_matrix.py tests/test_e2e_syslog_delivery.py tests/test_wiremock_integration.py);;
esac
set +e
# The private fixture/evidence parent directories remain 0700. The existing
# installer mode and APT contracts require the normal 022 test-process umask.
# Redirect before changing umask; do not loosen product admission or modes.
(umask 022; "$PY" -m pytest "${selection[@]}" --tb=short -q -p no:cacheprovider --junitxml="$EVIDENCE/junit.xml") > "$EVIDENCE/pytest-private.log" 2>&1
rc=$?
set -e
"$PY" "$ROOT/scripts/test/native-backend-report.py" "$EVIDENCE/junit.xml" "$rc" "$MODE" "$CHECKOUT_SHA" "$CHECKOUT_TREE"
exit "$rc"
