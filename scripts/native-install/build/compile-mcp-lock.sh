#!/usr/bin/env bash
# Compile the optional SDK against the existing native runtime lock.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
cd "$ROOT"
# Reuse the native install platform gate. No installation or activation here.
source scripts/native-install/lib/preflight.sh
native_probe_platform
DRC_PIP_COMPILE="${DRC_PIP_COMPILE:-pip-compile}"
[[ "$("$DRC_PIP_COMPILE" --version)" == "pip-compile, version 7.5.2" ]] || {
    echo 'ERROR: pip-tools 7.5.2 required' >&2
    exit 2
}
base=requirements/runtime.lock.txt
[[ -f "$base" ]] || { echo 'Native runtime lock required' >&2; exit 2; }
raw=$(mktemp requirements/.mcp-native-raw.XXXXXX)
candidate=$(mktemp requirements/.mcp-native-candidate.XXXXXX)
trap 'rm -f -- "$raw" "$candidate"' EXIT
base_digest=$(sha256sum "$base" | cut -d ' ' -f1)
# Keep already resolved optional versions unless the changed base/input requires a new resolution.
if [[ -f requirements/mcp-native.lock.txt ]]; then
    cp -- requirements/mcp-native.lock.txt "$raw"
fi
CUSTOM_COMPILE_COMMAND="scripts/native-install/build/compile-mcp-lock.sh" \
    "$DRC_PIP_COMPILE" --generate-hashes --strip-extras --no-emit-index-url \
    --no-emit-trusted-host --constraint "$base" --output-file "$raw" requirements-mcp.txt
{
    printf '# native-base-sha256: %s\n' "$base_digest"
    cat "$raw"
} > "$candidate"
python3.12 scripts/native-install/build/verify-mcp-lock.py --optional "$candidate"
chmod 0644 "$candidate"
mv -- "$candidate" requirements/mcp-native.lock.txt
