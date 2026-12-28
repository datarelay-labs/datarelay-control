#!/usr/bin/env bash
# Run Alembic migrations against the platform catalog from the host shell.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="$ROOT/.env"
PLATFORM_PG_PORT="${GDC_PLATFORM_POSTGRES_HOST_PORT:-55432}"

usage() {
  cat <<'EOF'
Usage: ./scripts/dev/alembic-upgrade.sh [--host]

  --host      Run alembic on the host against DATABASE_URL (default; accepted for compatibility)

See docs/dev/database-url-resolution.md
EOF
}

for arg in "$@"; do
  case "$arg" in
    --host) ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: unknown argument: $arg" >&2; exit 1 ;;
  esac
done

if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

export GDC_HOST_DATABASE_URL="${GDC_HOST_DATABASE_URL:-postgresql://gdc:gdc@127.0.0.1:${PLATFORM_PG_PORT}/gdc}"
export DATABASE_URL="${DATABASE_URL:-$GDC_HOST_DATABASE_URL}"

cd "$ROOT"
python3 -m alembic upgrade head
