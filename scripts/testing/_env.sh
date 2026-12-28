# shellcheck shell=bash
# Source from other scripts in this directory (not executed standalone).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
export GDC_REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
export GDC_TEST_POSTGRES_HOST_PORT="${GDC_TEST_POSTGRES_HOST_PORT:-55441}"
export GDC_TEST_WIREMOCK_HOST_PORT="${GDC_TEST_WIREMOCK_HOST_PORT:-28080}"
export GDC_TEST_SFTP_HOST_PORT="${GDC_TEST_SFTP_HOST_PORT:-22222}"
export SOURCE_E2E_SFTP_PORT="${SOURCE_E2E_SFTP_PORT:-$GDC_TEST_SFTP_HOST_PORT}"
export TEST_DATABASE_URL="${TEST_DATABASE_URL:-postgresql://gdc:gdc@127.0.0.1:${GDC_TEST_POSTGRES_HOST_PORT}/gdc_pytest}"
export WIREMOCK_BASE_URL="${WIREMOCK_BASE_URL:-http://127.0.0.1:${GDC_TEST_WIREMOCK_HOST_PORT}}"
