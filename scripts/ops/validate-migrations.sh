#!/usr/bin/env bash
# Read-only Alembic / DATABASE_URL consistency check (no DDL, no stamp, no truncate).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
STRICT=0
PRE_UPGRADE=0
JSON_OUT=0

usage() {
  cat <<EOF
Usage: $0 [--pre-upgrade] [--strict] [--json] [--host-only]

Validates:
  - Alembic script heads in the repository
  - alembic_version row in the target PostgreSQL database
  - orphan revisions (e.g. 20260513_0021_dl_parts)
  - common DATABASE_URL mis-targeting (gdc vs datarelay)

Exit codes: 0 ok, 2 fresh bootstrap (install continues), 3 warnings, 11 error (--strict maps warnings to 11).

Environment:
  DATABASE_URL              Target PostgreSQL database (native host)

--host-only is accepted for backward compatibility; validation always runs on the host.

Examples:
  $0 --pre-upgrade
  DATABASE_URL=postgresql://... $0 --strict
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
  --pre-upgrade) PRE_UPGRADE=1 ;;
  --strict) STRICT=1 ;;
  --json) JSON_OUT=1 ;;
  --host-only) ;;
  --help | -h) usage; exit 0 ;;
  *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
  esac
  shift
done

cd "$ROOT"

CLI_EXTRA=()
[[ "$PRE_UPGRADE" -eq 1 ]] && CLI_EXTRA+=(--pre-upgrade)
[[ "$STRICT" -eq 1 ]] && CLI_EXTRA+=(--strict)
[[ "$JSON_OUT" -eq 1 ]] && CLI_EXTRA+=(--json)

run_cli() {
  export PYTHONPATH="${ROOT}${PYTHONPATH:+:$PYTHONPATH}"
  python3 -m app.db.validate_migrations "$@"
}

echo "=== Alembic repository heads ==="
run_cli --print-alembic-heads
echo ""

echo "=== migration integrity ==="
set +e
run_cli "${CLI_EXTRA[@]}"
_rc=$?
set -e
exit "$_rc"
