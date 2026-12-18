#!/usr/bin/env bash
# Native Runtime E2E: native PostgreSQL + venv-installed product (no Docker).
#
# Starts, all as the invoking user on loopback only:
#   PostgreSQL (own throwaway cluster via initdb/pg_ctl), alembic upgrade head,
#   platform admin bootstrap, API (uvicorn), standalone scheduler, local fixtures
#   (mock HTTP source, webhook receiver, syslog TCP/UDP/TLS listeners),
# then drives one Stream -> 5 Routes -> 5 Destinations through the public API,
# lets the scheduler run it and verifies every delivered message byte-for-byte.
#
# Usage:
#   e2e/native-runtime/run-native-runtime-e2e.sh [--venv DIR] [--pg-bin DIR] [options]
# Options:
#   --venv DIR        virtualenv with the product requirements (+ datarelay-dataplane wheel)
#                     (default: $NRE_VENV, else the active $VIRTUAL_ENV)
#   --pg-bin DIR      directory with initdb/pg_ctl/postgres (PostgreSQL >= 14)
#                     (default: $NRE_PG_BIN, else `pg_config --bindir`)
#   --app-root DIR    product source tree to run (default: this checkout)
#   --evidence DIR    output directory (default: ./e2e/reports/native-runtime/<run-id>)
#   --attach-url URL  attach to the admitted disposable native HTTPS instance
#   --attach-env FILE canonical installed native env; attach never starts product processes
#   --keep-pgdata     do not delete the throwaway cluster directory at the end
#   --compare-with DIR  also compare every delivered message with the evidence of an
#                     earlier run (e.g. the pre-migration oracle tree); see compare.py
# Test-only env: NRE_PROTECTION_HASH_SALT fixes the protection hash salt so two runs
#   can be compared digest-for-digest (default: a random salt per run).
# Ports (env, loopback): NRE_PG_PORT=55790 NRE_API_PORT=28790 NRE_SOURCE_PORT=28791
#   NRE_WEBHOOK_PORT=28792 NRE_TCP_PORT=28793 NRE_UDP_PORT=28794 NRE_TLS_PORT=28795
# Exit code: 0 when every check passed, 1 on verification failure, 2+ on setup failure.
set -Eeuo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_ROOT="$(cd "$HERE/../.." && pwd)"
VENV="${NRE_VENV:-${VIRTUAL_ENV:-}}"
PG_BIN="${NRE_PG_BIN:-$(pg_config --bindir 2>/dev/null || true)}"
EVIDENCE=""
KEEP_PGDATA=0
COMPARE_WITH=""
ATTACH_URL=""
ATTACH_ENV=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --venv) VENV="$2"; shift 2 ;;
    --pg-bin) PG_BIN="$2"; shift 2 ;;
    --app-root) APP_ROOT="$(cd "$2" && pwd)"; shift 2 ;;
    --evidence) EVIDENCE="$2"; shift 2 ;;
    --attach-url) ATTACH_URL="$2"; shift 2 ;;
    --attach-env) ATTACH_ENV="$2"; shift 2 ;;
    --keep-pgdata) KEEP_PGDATA=1; shift ;;
    --compare-with) COMPARE_WITH="$(cd "$2" && pwd)"; shift 2 ;;
    -h|--help) sed -n '2,28p' "$0"; exit 0 ;;
    *) echo "ERROR: unknown argument $1" >&2; exit 2 ;;
  esac
done
if [[ -n "$ATTACH_URL" || -n "$ATTACH_ENV" ]]; then
  [[ -n "$ATTACH_URL" && -n "$ATTACH_ENV" && -n "$EVIDENCE" && "$KEEP_PGDATA" == 0 && -z "$COMPARE_WITH" ]] || {
    echo "ERROR: attach requires both arguments, new evidence, and no standalone options" >&2; exit 2;
  }
  exec /usr/bin/python3.12 -B "$HERE/attach.py" --attach-url "$ATTACH_URL" --attach-env "$ATTACH_ENV" --evidence "$EVIDENCE"
fi
[[ -x "$VENV/bin/python" ]] || { echo "ERROR: --venv must point at a virtualenv" >&2; exit 2; }
[[ -x "$PG_BIN/initdb" && -x "$PG_BIN/pg_ctl" ]] || { echo "ERROR: --pg-bin must contain initdb and pg_ctl" >&2; exit 2; }
PY="$VENV/bin/python"

PG_PORT="${NRE_PG_PORT:-55790}"
API_PORT="${NRE_API_PORT:-28790}"
SOURCE_PORT="${NRE_SOURCE_PORT:-28791}"
WEBHOOK_PORT="${NRE_WEBHOOK_PORT:-28792}"
TCP_PORT="${NRE_TCP_PORT:-28793}"
UDP_PORT="${NRE_UDP_PORT:-28794}"
TLS_PORT="${NRE_TLS_PORT:-28795}"
RUN_ID="nre-$(date -u +%Y%m%dT%H%M%SZ)-$$"
EVIDENCE="${EVIDENCE:-$APP_ROOT/e2e/reports/native-runtime/$RUN_ID}"
mkdir -p "$EVIDENCE"
EVIDENCE="$(cd "$EVIDENCE" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/nre-work.XXXXXX")"
PGDATA_DIR="$WORK/pgdata"
LOGS="$EVIDENCE/logs"
CAPTURE="$EVIDENCE/capture"
mkdir -p "$LOGS" "$CAPTURE"
echo "RUN_ID=$RUN_ID APP_ROOT=$APP_ROOT VENV=$VENV EVIDENCE=$EVIDENCE"

port_free() { ! (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }
for p in "$PG_PORT" "$API_PORT" "$SOURCE_PORT" "$WEBHOOK_PORT" "$TCP_PORT" "$TLS_PORT"; do
  port_free "$p" || { echo "ERROR: 127.0.0.1:$p is in use; pick other NRE_*_PORT values" >&2; exit 3; }
done

PIDS=()
cleanup() {
  local rc=$?
  set +e
  for pid in "${PIDS[@]}"; do
    kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null
  done
  sleep 1
  for pid in "${PIDS[@]}"; do
    kill -KILL -- "-$pid" 2>/dev/null || true
  done
  if [[ -d "$PGDATA_DIR" ]]; then
    "$PG_BIN/pg_ctl" -D "$PGDATA_DIR" -m fast -w stop >>"$LOGS/postgres-ctl.log" 2>&1
    [[ "$KEEP_PGDATA" == "1" ]] || rm -rf "$PGDATA_DIR"
  fi
  [[ "$KEEP_PGDATA" == "1" ]] || rm -rf "$WORK"
  echo "cleanup done (exit $rc)"
  exit "$rc"
}
trap cleanup EXIT

start_bg() {  # start_bg <name> <cmd...>; new session so the whole group can be stopped
  local name="$1"; shift
  setsid "$@" >"$LOGS/$name.log" 2>&1 < /dev/null &
  local pid=$!
  PIDS+=("$pid")
  echo "$pid" >"$EVIDENCE/$name.pid"
  echo "started $name pid=$pid"
}

# --- PostgreSQL (native, throwaway cluster) ---
"$PG_BIN/initdb" -D "$PGDATA_DIR" -U drc_e2e --auth=trust -E UTF8 --locale=C.UTF-8 >"$LOGS/initdb.log" 2>&1
"$PG_BIN/pg_ctl" -D "$PGDATA_DIR" -l "$LOGS/postgres.log" -w \
  -o "-p $PG_PORT -c listen_addresses=127.0.0.1 -c unix_socket_directories=$WORK" start >"$LOGS/postgres-ctl.log" 2>&1
DB_NAME="gdc_e2e_test"
"$PY" - "$PG_PORT" "$DB_NAME" <<'PY'
import sys, psycopg2
conn = psycopg2.connect(host="127.0.0.1", port=int(sys.argv[1]), user="drc_e2e", dbname="postgres")
conn.autocommit = True
conn.cursor().execute(f'CREATE DATABASE "{sys.argv[2]}"')
PY

# --- Runtime configuration (secrets generated per run, never written to evidence) ---
gen() { "$PY" -c 'import secrets; print(secrets.token_urlsafe(32))'; }
export DATABASE_URL="postgresql://drc_e2e@127.0.0.1:$PG_PORT/$DB_NAME"
export APP_ENV=development
export SECRET_KEY="$(gen)"
export JWT_SECRET_KEY="$(gen)"
export ENCRYPTION_KEY="$(gen)"
export REQUIRE_AUTH=true
export GDC_ROUTE_PROCESSING_ENABLED=true
export GDC_PROTECTION_ENABLED=true
export GDC_SENSITIVE_DETECTION_ENABLED=true
export GDC_CLASSIFICATION_ENABLED=true
export GDC_ENABLE_IN_PROCESS_SCHEDULER=false
export ENABLE_DEV_VALIDATION_LAB=false
export GDC_PROTECTION_HASH_SALT="${NRE_PROTECTION_HASH_SALT:-$(gen)}"
export GDC_STREAM_RUN_LOCK_DIR="$WORK/stream-locks"
export GDC_SEED_ADMIN_PASSWORD="Nre-$(gen)"
export NRE_ADMIN_NEW_PASSWORD="Nre-$(gen)"
export PYTHONPATH="$APP_ROOT"
mkdir -p "$GDC_STREAM_RUN_LOCK_DIR"
cd "$APP_ROOT"

# Which data plane does this tree import? (recorded as evidence)
"$PY" - >"$EVIDENCE/runtime-identity.json" <<'PY'
import importlib.util, json, sys
info = {"python": sys.version.split()[0], "executable": sys.executable}
spec = importlib.util.find_spec("datarelay_dataplane")
info["datarelay_dataplane"] = spec.origin if spec else None
for name in ("jsonata", "jsonpath_ng"):
    s = importlib.util.find_spec(name)
    info[name] = s.origin if s else None
import app.main  # noqa: F401  (import check of the product)
dp = sys.modules.get("datarelay_dataplane")
info["dataplane_loaded_by_app"] = getattr(getattr(dp, "_native", None), "__file__", None) if dp else None
print(json.dumps(info, indent=2))
PY
cat "$EVIDENCE/runtime-identity.json"
APP_COMMIT="unknown"; [[ -e "$APP_ROOT/.git" ]] && APP_COMMIT="$(git -C "$APP_ROOT" rev-parse HEAD 2>/dev/null || echo unknown)"
"$PY" - "$RUN_ID" "$APP_ROOT" "$APP_COMMIT" >"$EVIDENCE/run-meta.json" <<'PY'
import hashlib, json, os, sys
salt = os.environ["GDC_PROTECTION_HASH_SALT"]
print(json.dumps({
    "run_id": sys.argv[1],
    "app_root": sys.argv[2],
    "app_commit": sys.argv[3],
    # fingerprint only (lets compare.py decide whether digests are comparable)
    "hash_salt_fingerprint": hashlib.sha256(salt.encode()).hexdigest()[:16],
    "fixed_hash_salt": bool(os.environ.get("NRE_PROTECTION_HASH_SALT")),
}, indent=2))
PY

"$PY" -m alembic upgrade head >"$LOGS/alembic.log" 2>&1
"$PY" -m app.db.seed --platform-admin-only >"$LOGS/admin-seed.log" 2>&1

# --- Fixtures (self-signed loopback certificate for the TLS listener) ---
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj "/CN=127.0.0.1" \
  -addext "subjectAltName=IP:127.0.0.1" -keyout "$WORK/tls.key" -out "$WORK/tls.crt" >"$LOGS/openssl.log" 2>&1
cp "$WORK/tls.crt" "$EVIDENCE/tls-ca.crt"
start_bg fixtures "$PY" -I "$HERE/fixtures.py" --out "$CAPTURE" \
  --source-port "$SOURCE_PORT" --webhook-port "$WEBHOOK_PORT" --tcp-port "$TCP_PORT" \
  --udp-port "$UDP_PORT" --tls-port "$TLS_PORT" --tls-cert "$WORK/tls.crt" --tls-key "$WORK/tls.key"

# --- Product processes (same process model as the native dev/e2e scripts) ---
start_bg api "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$API_PORT" --workers 2
start_bg scheduler "$PY" -m app.scheduler.standalone

for _ in $(seq 1 90); do
  [[ -f "$CAPTURE/fixtures.ready" ]] && curl -sf "http://127.0.0.1:$API_PORT/health" >/dev/null && break
  sleep 1
done
curl -sf "http://127.0.0.1:$API_PORT/health" >/dev/null || { echo "ERROR: API not healthy" >&2; tail -50 "$LOGS/api.log" >&2; exit 4; }

COMPARE_ARGS=()
[[ -n "$COMPARE_WITH" ]] && COMPARE_ARGS=(--compare-with "$COMPARE_WITH")
set +e
"$PY" -I "$HERE/driver.py" "${COMPARE_ARGS[@]}" \
  --api "http://127.0.0.1:$API_PORT" --capture "$CAPTURE" --evidence "$EVIDENCE" \
  --source-url "http://127.0.0.1:$SOURCE_PORT" --webhook-url "http://127.0.0.1:$WEBHOOK_PORT" \
  --tcp-port "$TCP_PORT" --udp-port "$UDP_PORT" --tls-port "$TLS_PORT" --tls-ca "$EVIDENCE/tls-ca.crt"
DRIVER_RC=$?
set -e
echo "driver exit=$DRIVER_RC; report: $EVIDENCE/report.json"
exit "$DRIVER_RC"
