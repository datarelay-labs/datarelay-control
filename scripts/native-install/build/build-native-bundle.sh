#!/usr/bin/env bash
# Build only; never sign, publish or install the resulting artifact.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$HERE/build-native-bundle.py" "$@"
