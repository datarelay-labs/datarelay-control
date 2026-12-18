#!/usr/bin/env bash
# Hosted, private product qualification; no signed bundle admission or install.
set -Eeuo pipefail
umask 077
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
[[ "$#" == 1 && "$RUNNER_ENVIRONMENT" == github-hosted &&
   "$GITHUB_REPOSITORY" == datarelay-labs/datarelay-control &&
   "$(git rev-parse HEAD)" == "$GITHUB_SHA" && -z "$(git status --porcelain)" ]]
WORK="$(realpath "$1")"
[[ -d "$WORK" && "$(ls -A "$WORK")" == frontend ]]
command -v nginx >/dev/null
test -x /usr/lib/postgresql/16/bin/initdb
(cd "$WORK/frontend" && sha256sum -c "datarelay-control-frontend-$GITHUB_SHA.tar.gz.sha256")
mkdir "$WORK/dist" "$WORK/wheels" "$WORK/first-party"
tar -xzf "$WORK/frontend/datarelay-control-frontend-$GITHUB_SHA.tar.gz" -C "$WORK/dist"
bash scripts/native/build-wheel.sh --out "$WORK/dataplane" --smoke --compatibility manylinux_2_34
(cd "$WORK/dataplane" && sha256sum -c SHA256SUMS)
(cd vendor/onprem-security && sha256sum -c SHA256SUMS)
cp "$WORK/dataplane"/datarelay_dataplane-*.whl vendor/onprem-security/datarelay_onprem_security-*.whl "$WORK/first-party/"
for lock in requirements/runtime.lock.txt requirements/mcp-native.lock.txt; do
    python -m pip download --no-deps --only-binary=:all: --require-hashes -r "$lock" -d "$WORK/wheels"
done
python scripts/native-install/build/stage-runtime-profile.py --source "$ROOT" --wheel-dir "$WORK/wheels" \
    --first-party-dir "$WORK/first-party" --out "$WORK/profile" --with-mcp
python3.12 -m venv "$WORK/runtime"
"$WORK/runtime/bin/python" -m pip --isolated install --no-index --no-deps --only-binary=:all: \
    --require-hashes --find-links "$WORK/profile/wheelhouse" -r "$WORK/profile/runtime.lock.txt"
"$WORK/runtime/bin/python" -m pip install pytest==8.4.2
"$WORK/runtime/bin/python" -m pip check
"$WORK/runtime/bin/python" -c 'import datarelay_dataplane, mcp; from pathlib import Path; assert Path(datarelay_dataplane._native.__file__).suffix == ".so"'
bash e2e/native-install/run-pg-nonsuperuser.sh --venv "$WORK/runtime" \
    --pg-bin /usr/lib/postgresql/16/bin --evidence "$WORK/product-evidence" --product-frontend "$WORK/dist"
test "$(cat "$WORK/product-evidence/exit-status")" = 0
