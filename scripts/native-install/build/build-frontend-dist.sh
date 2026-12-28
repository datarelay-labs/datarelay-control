#!/usr/bin/env bash
# Produce a native frontend archive from the checked-out lockfile and sources.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
[[ $# -eq 2 && "$1" == --out ]] || { echo "Usage: $0 --out DIR" >&2; exit 2; }
[[ "$(node -p 'process.versions.node.split(".")[0]')" == 20 ]] || { echo "Node 20 required" >&2; exit 2; }
mkdir -p -- "$2"
OUT="$(cd -- "$2" && pwd)"
[[ -z "$(git -C "$ROOT" status --porcelain)" ]] || { echo "Clean source tree required" >&2; exit 2; }
SHA="$(git -C "$ROOT" rev-parse HEAD)"
NAME="datarelay-control-frontend-$SHA.tar.gz"
[[ ! -e "$OUT/$NAME" && ! -e "$OUT/$NAME.sha256" ]] || { echo "Refusing to overwrite an existing artifact" >&2; exit 2; }
# The release feature flags must match the historical production frontend.
export VITE_OSS_RELEASE_MODE=true
export VITE_AI_GATEWAY_FOUNDATION=false
cd "$ROOT/frontend"
npm ci --no-audit --no-fund
npm run build
test -f dist/index.html
test -d dist/assets
[[ "$(git -C "$ROOT" rev-parse HEAD)" == "$SHA" && -z "$(git -C "$ROOT" status --porcelain)" ]] || { echo "Source tree changed during build" >&2; exit 2; }
# Reproducible archive metadata; the archive never contains node_modules or npm configuration.
tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner -C dist -cf - . | gzip -n > "$OUT/$NAME"
(cd "$OUT" && sha256sum "$NAME" > "$NAME.sha256" && sha256sum -c "$NAME.sha256")
