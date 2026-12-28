#!/usr/bin/env bash
# Trusted pre-venv bootstrap; run from a separately trusted distribution.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$HERE/lib/verify-bundle.py" "$@"
