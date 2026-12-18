#!/usr/bin/env bash
# Compile the native runtime lock on the supported target only.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
cd "$ROOT"
# shellcheck source=../lib/preflight.sh
source scripts/native-install/lib/preflight.sh
native_probe_platform
DRC_PIP_COMPILE="${DRC_PIP_COMPILE:-pip-compile}"
[[ "$("$DRC_PIP_COMPILE" --version)" == "pip-compile, version 7.5.2" ]] || {
    echo 'ERROR: pip-tools 7.5.2 required' >&2
    exit 2
}
# The compiler toolchain itself belongs to a separate venv; no runtime installs.
CUSTOM_COMPILE_COMMAND="scripts/native-install/build/compile-lock.sh" \
    "$DRC_PIP_COMPILE" --generate-hashes --strip-extras --no-emit-index-url \
    --no-emit-trusted-host --output-file requirements/runtime.lock.txt requirements/runtime.in
