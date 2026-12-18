#!/usr/bin/env bash
# Deterministic fixture data for source adapter E2E (MinIO, fixture PostgreSQL, SFTP).
# Requires: docker compose stack with minio-test, postgres-query-test, sftp-test (see docker-compose.test.yml).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
COMPOSE_FILE="${GDC_TEST_COMPOSE_FILE:-$ROOT/docker-compose.test.yml}"
export PYTHONPATH="$ROOT"

SQL="$(cat "$ROOT/scripts/testing/source-e2e/seed.sql")"

PG_FIXTURE_CONTAINER="${SOURCE_E2E_PG_FIXTURE_CONTAINER:-${GDC_TEST_CONTAINER_PREFIX:-gdc}-postgres-query-test}"
SFTP_CONTAINER="${SOURCE_E2E_SFTP_CONTAINER:-${GDC_TEST_CONTAINER_PREFIX:-gdc}-sftp-test}"

if command -v docker >/dev/null 2>&1; then
  if docker ps --format '{{.Names}}' | grep -qx "$PG_FIXTURE_CONTAINER"; then
    echo "Seeding postgres-query-test ($PG_FIXTURE_CONTAINER / source_e2e_rows) …"
    docker exec -i "$PG_FIXTURE_CONTAINER" psql -U gdc_fixture -d gdc_query_fixture -v ON_ERROR_STOP=1 -c "$SQL"
  else
    echo "WARN: $PG_FIXTURE_CONTAINER not running; skip DB fixture seed (psql fallback below)."
  fi
else
  echo "WARN: docker not found."
fi

PG_URL="${SOURCE_E2E_PG_FIXTURE_URL:-postgresql://gdc_fixture:gdc_fixture_pw@127.0.0.1:55433/gdc_query_fixture}"
if command -v psql >/dev/null 2>&1; then
  if pg_isready -h 127.0.0.1 -p 55433 -U gdc_fixture -d gdc_query_fixture >/dev/null 2>&1; then
    echo "Seeding fixture DB via psql …"
    psql "$PG_URL" -v ON_ERROR_STOP=1 -c "$SQL"
  fi
fi

export MINIO_ENDPOINT="${SOURCE_E2E_MINIO_ENDPOINT:-http://127.0.0.1:59000}"
export MINIO_ACCESS_KEY="${SOURCE_E2E_MINIO_ACCESS_KEY:-gdcminioaccess}"
export MINIO_SECRET_KEY="${SOURCE_E2E_MINIO_SECRET_KEY:-gdcminioaccesssecret12}"
export MINIO_BUCKET="${SOURCE_E2E_MINIO_BUCKET:-gdc-source-e2e}"

python3 "$ROOT/scripts/testing/source-e2e/seed-s3.py"

if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' | grep -qx "$SFTP_CONTAINER"; then
  TMP="$(mktemp -d)"
  trap 'rm -rf "$TMP"' EXIT
  cp "$ROOT/scripts/testing/source-e2e/e2e-remote.ndjson" "$TMP/e2e-remote.ndjson"
  cp "$ROOT/scripts/testing/source-e2e/e2e-remote.csv" "$TMP/e2e-remote.csv"
  docker cp "$TMP/e2e-remote.ndjson" "$SFTP_CONTAINER:/home/gdc/upload/e2e-remote.ndjson"
  docker cp "$TMP/e2e-remote.csv" "$SFTP_CONTAINER:/home/gdc/upload/e2e-remote.csv"
  echo "Seeded SFTP files on $SFTP_CONTAINER under upload/e2e-remote.ndjson and e2e-remote.csv"
else
  echo "WARN: $SFTP_CONTAINER not running; skip SFTP file copy."
fi

echo "Source E2E fixture seed complete."
