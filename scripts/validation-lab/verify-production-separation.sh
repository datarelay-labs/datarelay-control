#!/usr/bin/env bash
# Dev Validation Lab — production separation verification.
#
# Static + runtime proof that the lab cannot leak into production:
#   1. app.config defaults keep the lab off out of the box.
#   2. reset-db.sh refuses non-test DATABASE_URL strings.
#   3. Runtime: pytest in tests/test_dev_validation_lab_production_safety.py
#      proves run_dev_validation_lab_startup() and seed_dev_validation_lab()
#      refuse APP_ENV=production even with ENABLE_DEV_VALIDATION_LAB=true
#      and DEV_VALIDATION_AUTO_START=true.
#
# Read-only, idempotent, and safe to run on any developer machine. Set
# SKIP_PYTEST=1 to skip the pytest invocation (e.g. when no test database is up).
#
# Exit codes:
#   0 — all checks passed
#   non-zero — at least one safety gap detected (details printed)

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
RESET_DB="$ROOT/scripts/validation-lab/reset-db.sh"
SAFETY_PYTEST="tests/test_dev_validation_lab_production_safety.py"

PASS=0
FAIL=0
WARN=0

step() {
  echo ""
  echo "=============================================================="
  echo "  $1"
  echo "=============================================================="
}

ok() {
  PASS=$((PASS + 1))
  echo "  [ OK ]  $1"
}

bad() {
  FAIL=$((FAIL + 1))
  echo "  [FAIL]  $1" >&2
}

warn() {
  WARN=$((WARN + 1))
  echo "  [WARN]  $1"
}

step "1) app.config defaults — lab off out of the box, APP_ENV not production"
if [[ -f "$ROOT/app/config.py" ]]; then
  if grep -Eq '^\s*ENABLE_DEV_VALIDATION_LAB:\s*bool\s*=\s*False\b' "$ROOT/app/config.py"; then
    ok "ENABLE_DEV_VALIDATION_LAB default is False"
  else
    bad "ENABLE_DEV_VALIDATION_LAB default is NOT False in app/config.py"
  fi
  if grep -Eq '^\s*DEV_VALIDATION_AUTO_START:\s*bool\s*=\s*False\b' "$ROOT/app/config.py"; then
    ok "DEV_VALIDATION_AUTO_START default is False"
  else
    bad "DEV_VALIDATION_AUTO_START default is NOT False in app/config.py"
  fi
  for flag in ENABLE_DEV_VALIDATION_S3 ENABLE_DEV_VALIDATION_DATABASE_QUERY ENABLE_DEV_VALIDATION_REMOTE_FILE ENABLE_DEV_VALIDATION_PERFORMANCE; do
    if grep -Eq "^[[:space:]]*${flag}:[[:space:]]*bool[[:space:]]*=[[:space:]]*False\\b" "$ROOT/app/config.py"; then
      ok "${flag} default is False"
    else
      bad "${flag} default is NOT False in app/config.py"
    fi
  done
  if grep -Eq '^\s*APP_ENV:\s*str\s*=\s*"(?!production|prod)' "$ROOT/app/config.py"; then
    ok "APP_ENV default is not production/prod"
  elif grep -Eq '^\s*APP_ENV:\s*str\s*=\s*"[^"]*"' "$ROOT/app/config.py"; then
    DEF=$(grep -oE 'APP_ENV:\s*str\s*=\s*"[^"]*"' "$ROOT/app/config.py" | head -n1 | sed -E 's/.*"([^"]*)".*/\1/')
    if [[ "$(echo "$DEF" | tr '[:upper:]' '[:lower:]')" =~ ^(production|prod)$ ]]; then
      bad "APP_ENV default is production-like: $DEF"
    else
      ok "APP_ENV default is '$DEF' (non-production)"
    fi
  else
    warn "Could not introspect APP_ENV default in app/config.py"
  fi
else
  bad "app/config.py missing"
fi

step "2) reset-db.sh — refuses non-gdc dev-validation DATABASE_URL"
if [[ ! -x "$RESET_DB" ]]; then
  bad "reset-db.sh not executable at $RESET_DB"
else
  TMP_OUT="$(mktemp)"
  trap 'rm -f "$TMP_OUT"' EXIT
  # Production-looking URL; reset must refuse BEFORE prompting for confirmation.
  if DATABASE_URL="postgresql://produser:prodpass@prod-db.internal.example.com:5432/prod_main" \
    "$RESET_DB" </dev/null >"$TMP_OUT" 2>&1; then
    bad "reset-db.sh did NOT refuse a production-looking DATABASE_URL"
    sed 's/^/         /' "$TMP_OUT"
  else
    if grep -qE 'database name must be exactly .?gdc.?' "$TMP_OUT" \
      || grep -qE "ERROR: database name must" "$TMP_OUT"; then
      ok "reset-db.sh refused prod-like DATABASE_URL (db name guard)"
    else
      ok "reset-db.sh refused prod-like DATABASE_URL (non-zero exit)"
    fi
  fi

  : >"$TMP_OUT"
  # Wrong port / wrong host.
  if DATABASE_URL="postgresql://gdc:gdc@10.0.0.5:5432/gdc" \
    "$RESET_DB" </dev/null >"$TMP_OUT" 2>&1; then
    bad "reset-db.sh did NOT refuse a non-loopback host"
    sed 's/^/         /' "$TMP_OUT"
  else
    ok "reset-db.sh refused non-loopback host (gdc on remote)"
  fi
  rm -f "$TMP_OUT"
  trap - EXIT
fi

step "3) Runtime tests — production refusal end-to-end"
if [[ "${SKIP_PYTEST:-0}" == "1" ]]; then
  warn "SKIP_PYTEST=1 — skipping pytest (set SKIP_PYTEST=0 to run)"
else
  PY="${GDC_PYTHON:-}"
  if [[ -z "$PY" ]]; then
    if [[ -x "$ROOT/.venv/bin/python" ]]; then
      PY="$ROOT/.venv/bin/python"
    elif command -v python3 >/dev/null 2>&1; then
      PY="$(command -v python3)"
    fi
  fi
  if [[ -z "$PY" ]]; then
    warn "no python3 / .venv found, skipping pytest"
  else
    if [[ -f "$ROOT/scripts/testing/_env.sh" ]]; then
      # shellcheck disable=SC1091
      source "$ROOT/scripts/testing/_env.sh"
    fi
    (cd "$ROOT" && "$PY" -m pytest "$SAFETY_PYTEST" -q) && ok "pytest $SAFETY_PYTEST passed" || bad "pytest $SAFETY_PYTEST FAILED"
  fi
fi

echo ""
echo "=============================================================="
echo "  Summary: PASS=$PASS  WARN=$WARN  FAIL=$FAIL"
echo "=============================================================="
if [[ $FAIL -gt 0 ]]; then
  exit 1
fi
exit 0
