#!/usr/bin/env bash
# Native operations profile: observation only until public lifecycle effects
# receive their own qualification and owner authorization.
set -Eeuo pipefail
umask 077
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
[[ $# == 1 ]] || exit 2
case "$1" in
    backup|upgrade|rollback)
        # Do not silently substitute a legacy operation, internal dispatcher,
        # plan or historical qualification for a public effect.
        printf 'NATIVE_OPERATION=NOT_QUALIFIED: %s public effect is disabled; see native operator guides\n' "$1" >&2
        exit 3;;
    health)
        [[ "$(id -u)" == 0 && -n "${ORIGINAL_BUNDLE:-}" &&
           -n "${TRUSTED_KEY:-}" && -n "${PUBLISHER_PIN:-}" &&
           -n "${PUBLISHER:-}" ]] || {
            echo 'NATIVE_HEALTH=REFUSED: authorized installed-host observation and independent trust inputs required' >&2; exit 2;
        }
        args=(status --bundle "$ORIGINAL_BUNDLE" --trusted-public-key "$TRUSTED_KEY"
              --expected-public-key-sha256 "$PUBLISHER_PIN" --expected-publisher "$PUBLISHER")
        if [[ -n "${ACTIVE_BUNDLE:-}" ]]; then args+=(--active-bundle "$ACTIVE_BUNDLE"); fi
        if [[ -n "${DATABASE_URL_FILE:-}" ]]; then args+=(--database-url-file "$DATABASE_URL_FILE"); fi
        # A successful status exit with an unexpected result is not healthy.
        # The existing operator owns all host admission and HTTPS checks.
        result="$(bash "$ROOT/scripts/native-install/operator.sh" "${args[@]}")" || exit 3
        python3 -I -c 'import json,sys; r=json.load(sys.stdin); ok=isinstance(r,dict) and r.get("status")=="ALREADY_INSTALLED" and r.get("changed") is False; print("NATIVE_HEALTH=PASS") if ok else sys.exit("NATIVE_HEALTH=FAIL")' <<< "$result";;
    restore-test)
        exec bash "$ROOT/scripts/test/run-native-restore-test.sh";;
    *) exit 2;;
esac
