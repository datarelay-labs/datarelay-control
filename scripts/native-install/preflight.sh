#!/usr/bin/env bash
# Platform matrix only: no writes, package installation or service operations.
set -Eeuo pipefail
if (( $# != 0 )); then
    printf 'Usage: %s\n' "$0" >&2
    exit 2
fi
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/preflight.sh
source "$HERE/lib/preflight.sh"
native_probe_platform
