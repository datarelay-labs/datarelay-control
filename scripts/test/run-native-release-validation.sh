#!/usr/bin/env bash
# Native qualification commands for the existing reusable release profile.
# No release dispatch, artifact publication, install or production mutation.
set -Eeuo pipefail
umask 077
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
source "$ROOT/scripts/test/native-release-context.sh"
[[ $# == 1 ]] || exit 2
case "$1" in
    setup)
        if [[ "${RELEASE_PHASE:-}" == post-release ]]; then
            native_release_context post-release || exit 2
            # No package setup on the generic post-release lane.
            exit 0
        fi
        native_release_context qualify || exit 2;;
    full|smoke|regression) native_release_context qualify || exit 2;;
    public-smoke)
        native_release_context post-release || exit 2
        # No implicit privilege escalation or installation. These are
        # independently supplied trust inputs on an already authorized host.
        if [[ "$(id -u)" != 0 || -z "${GDC_NATIVE_SMOKE_BUNDLE:-}" ||
              -z "${GDC_NATIVE_SMOKE_TRUSTED_KEY:-}" || -z "${GDC_NATIVE_SMOKE_PUBLISHER_PIN:-}" ||
              -z "${GDC_NATIVE_SMOKE_PUBLISHER:-}" || -z "${GDC_NATIVE_SMOKE_ARTIFACT_SHA256:-}" ]]; then
            echo 'NATIVE_PUBLIC_SMOKE=NOT_QUALIFIED: separately authorized installed native release and strict artifact evidence required' >&2
            exit 3
        fi
        smoke_args=(--expected-sha "$EXPECTED_SHA" --expected-artifact-sha256 "$GDC_NATIVE_SMOKE_ARTIFACT_SHA256"
            --bundle "$GDC_NATIVE_SMOKE_BUNDLE" --trusted-public-key "$GDC_NATIVE_SMOKE_TRUSTED_KEY"
            --expected-public-key-sha256 "$GDC_NATIVE_SMOKE_PUBLISHER_PIN" --expected-publisher "$GDC_NATIVE_SMOKE_PUBLISHER")
        if [[ -n "${GDC_NATIVE_SMOKE_ACTIVE_BUNDLE:-}" ]]; then
            smoke_args+=(--active-bundle "$GDC_NATIVE_SMOKE_ACTIVE_BUNDLE")
        fi
        if [[ -n "${GDC_NATIVE_SMOKE_DATABASE_URL_FILE:-}" ]]; then
            smoke_args+=(--database-url-file "$GDC_NATIVE_SMOKE_DATABASE_URL_FILE")
        fi
        exec python3 "$ROOT/scripts/native-install/public-smoke.py" "${smoke_args[@]}";;
    *) exit 2;;
esac
[[ "$(id -u)" != 0 ]] || exit 2
if [[ "$1" == setup ]]; then
    # Use existing hosted-native dependencies. Refuse unsupported runner
    # rather than switching to a container or using a shared database.
    . /etc/os-release
    [[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 && "$(uname -m)" == x86_64 ]] || exit 2
    for executable in initdb pg_ctl psql; do test -x "/usr/lib/postgresql/16/bin/$executable"; done
    command -v java >/dev/null
    command -v rustup >/dev/null
    command -v npm >/dev/null
    [[ "$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')" == 3.12 ]] || exit 2
    pin="$(sed -n 's/^channel *= *"\([^"]*\)".*/\1/p' native/rust-toolchain.toml)"
    [[ "$pin" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || exit 2
    rustup toolchain install "$pin" --profile minimal --component rustfmt --component clippy
    sudo apt-get update -qq
    sudo apt-get install -y apt-utils
    RUSTUP_TOOLCHAIN="$pin" python3 -m pip install -r requirements.txt
    (cd frontend && npm ci)
    exit 0
fi
# One owned evidence directory per invocation; two operational passes do
# not reuse a previous PostgreSQL cluster, WireMock JVM or evidence.
[[ -d "$RUNNER_TEMP" && ! -L "$RUNNER_TEMP" && -O "$RUNNER_TEMP" ]] || exit 2
work="$(mktemp -d "$RUNNER_TEMP/native-release-$1.XXXXXX")"
bash "$ROOT/scripts/test/run-native-backend.sh" "$(command -v python3)" /usr/lib/postgresql/16/bin "$work/evidence" "$1" release-contract
