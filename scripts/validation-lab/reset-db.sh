#!/usr/bin/env bash
# Dev Validation Lab — destructive reset for the isolated lab database.
#
# This wraps scripts/dev-validation/reset-dev-validation-db.sh, which:
#   - Refuses to run unless DATABASE_URL points at the lab test profile
#     (host 127.0.0.1/localhost/::1, dev-validation port, user gdc, database gdc).
#   - Waits up to 120s for PostgreSQL (start the lab PostgreSQL 16 server first).
#   - Requires interactive confirmation: type 'RESET GDC DEV DB'.
#   - Drops the public schema in gdc and re-runs `alembic upgrade head`.
#   - Never touches production / your dev DB.
#
# This script is NEVER auto-invoked. Run it only when the lab database reports
# schema drift on gdc.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
UNDERLYING="$ROOT/scripts/dev-validation/reset-dev-validation-db.sh"

if [[ ! -x "$UNDERLYING" ]]; then
  echo "ERROR: cannot execute $UNDERLYING" >&2
  exit 1
fi

set +e
"$UNDERLYING" "$@"
EC=$?
set -e

if [[ "$EC" -eq 0 ]]; then
  echo ""
  echo "  gdc dev-validation DB reset complete (schema recreated, migrations at head)."
fi
exit "$EC"
