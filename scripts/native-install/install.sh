#!/usr/bin/env bash
# Native installation admission; no host effectful backend yet.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$HERE/lib/install-plan.py" "$@"
