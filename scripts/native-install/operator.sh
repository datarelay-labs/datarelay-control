#!/usr/bin/env bash
# Authenticated read-only native lifecycle commands.
set -Eeuo pipefail
HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$HERE/lib/operator-cli.py" "$@"
