#!/usr/bin/env bash
# Fresh, owned Native PostgreSQL 16 fixture. Never operates on an existing cluster.
set -Eeuo pipefail
umask 077
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
VENV="" PG_BIN="" EVIDENCE="" PORT=55792 PRODUCT_FRONTEND=""
while (( $# )); do
  [[ $# -ge 2 ]] || exit 2
  case "$1" in
    --venv) VENV="$2";;
    --pg-bin) PG_BIN="$2";;
    --evidence) EVIDENCE="$2";;
    --port) PORT="$2";;
    --product-frontend) PRODUCT_FRONTEND="$2";;
    *) echo "Unknown fixture option" >&2; exit 2;;
  esac
  shift 2
done
[[ "$(id -u)" -ne 0 && -x "$VENV/bin/python" && -x "$PG_BIN/initdb" && -x "$PG_BIN/pg_ctl" && -n "$EVIDENCE" ]] || {
  echo "Use an unprivileged user and explicit venv, PostgreSQL binaries and new evidence directory" >&2; exit 2;
}
[[ "$PORT" =~ ^[0-9]{4,5}$ ]] && (( 10#$PORT >= 1024 && 10#$PORT <= 65535 )) || exit 2
PORT=$((10#$PORT))
ADMIN="$(id -un)"
[[ "$ADMIN" =~ ^[A-Za-z_][A-Za-z0-9_-]*$ ]] || exit 2
command -v ss >/dev/null
[[ -z "$(ss -Hltn "sport = :$PORT")" ]] || { echo "Fixture port occupied" >&2; exit 3; }
mkdir -m 700 -- "$EVIDENCE"
EVIDENCE="$(realpath "$EVIDENCE")"
T="$(mktemp -d /tmp/drc-nonsuperuser.XXXXXX)"
cleanup() {
    local rc=$?
    trap - EXIT
    if [[ -f "$T/data/postmaster.pid" ]]; then
        if ! "$PG_BIN/pg_ctl" -D "$T/data" -m fast -w stop >> "$EVIDENCE/postgres.log" 2>&1; then
            printf 'Fixture shutdown failed; retained owned data at %s\n' "$T" >&2
            exit 1
        fi
    fi
    # T was created above by this process, not supplied by a caller.
    rm -r -- "$T"
    printf '%s\n' "$rc" > "$EVIDENCE/exit-status"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
mkdir -m 700 "$T/socket"
"$PG_BIN/initdb" -D "$T/data" -U "$ADMIN" --auth-local=peer --auth-host=reject -E UTF8 --locale=C.UTF-8 > "$EVIDENCE/initdb.log" 2>&1
cat "$ROOT/packaging/native/postgres/drcontrol.conf" >> "$T/data/postgresql.conf"
{
  printf 'local all %s peer\n' "$ADMIN"
  printf 'host gdc_e2e_test datarelay_control 127.0.0.1/32 scram-sha-256\n'
  printf 'host gdc_pytest datarelay_control 127.0.0.1/32 scram-sha-256\n'
} > "$T/data/pg_hba.conf"
"$PG_BIN/pg_ctl" -D "$T/data" -l "$EVIDENCE/postgres.log" -o "-p $PORT -c unix_socket_directories=$T/socket -c unix_socket_permissions=0700" -w start
cd "$ROOT"
product_args=()
if [[ -n "$PRODUCT_FRONTEND" ]]; then
    product_args=(--product-frontend "$PRODUCT_FRONTEND")
fi
"$VENV/bin/python" e2e/native-install/pg-nonsuperuser.py "${product_args[@]}" --socket "$T/socket" --data "$T/data" --port "$PORT" --admin "$ADMIN" --evidence "$EVIDENCE/result"
