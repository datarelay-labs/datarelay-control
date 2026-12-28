#!/usr/bin/env bash
# Qualification artifacts only. No production signer, release upload or host install.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
[[ "$#" == 1 && "$RUNNER_ENVIRONMENT" == github-hosted &&
   "$GITHUB_REPOSITORY" == datarelay-labs/datarelay-control &&
   "$(git rev-parse HEAD)" == "$GITHUB_SHA" && -z "$(git status --porcelain)" ]]
SNAPSHOT=20261215T000000Z
WORK="$(realpath "$1")"
[[ -d "$WORK" && "$(ls -A "$WORK")" == frontend ]]
test -f "$WORK/frontend/datarelay-control-frontend-$GITHUB_SHA.tar.gz"
(cd "$WORK/frontend" && sha256sum -c "datarelay-control-frontend-$GITHUB_SHA.tar.gz.sha256")
mkdir "$WORK/wheels" "$WORK/first-party" "$WORK/unsigned"
bash scripts/native/build-wheel.sh --out "$WORK/dataplane" --smoke --compatibility manylinux_2_34
(cd "$WORK/dataplane" && sha256sum -c SHA256SUMS)
(cd vendor/onprem-security && sha256sum -c SHA256SUMS)
cp "$WORK/dataplane"/datarelay_dataplane-*.whl vendor/onprem-security/datarelay_onprem_security-*.whl "$WORK/first-party/"
python -m pip download --only-binary=:all: --require-hashes -r requirements/runtime.lock.txt -d "$WORK/wheels"
python scripts/native-install/build/stage-runtime-profile.py --source "$ROOT" --wheel-dir "$WORK/wheels" \
    --first-party-dir "$WORK/first-party" --out "$WORK/profile"
python3.12 -m venv "$WORK/runtime"
"$WORK/runtime/bin/python" -m pip --isolated install --no-index --no-deps --only-binary=:all: \
    --require-hashes --find-links "$WORK/profile/wheelhouse" -r "$WORK/profile/runtime.lock.txt"
"$WORK/runtime/bin/python" -m pip check
# Verify the actual rebuilt wheel, not an older installed extension.
"$WORK/runtime/bin/python" -c 'import datarelay_dataplane; from pathlib import Path; assert Path(datarelay_dataplane._native.__file__).suffix == ".so" and datarelay_dataplane.__version__'
"$WORK/runtime/bin/python" e2e/native-install/verify_control_wheel.py "$ROOT/LICENSE"
DRC_SBOM_TOOLS="$DRC_SBOM_TOOLS" bash scripts/native-install/build/build-sbom.sh \
    "$WORK/profile/runtime.lock.txt" "$WORK/runtime/bin/python" "$WORK/sbom" --test-only
bash scripts/native-install/build/collect-noble-debs.sh --snapshot "$SNAPSHOT" --out "$WORK/os"
cp "$WORK/os/sbom/"* "$WORK/sbom/"
for version in 0.0.1 0.0.2; do
    bash scripts/native-install/build/build-native-bundle.sh --commit "$GITHUB_SHA" --version "$version" \
        --frontend-archive "$WORK/frontend/datarelay-control-frontend-$GITHUB_SHA.tar.gz" \
        --wheel-dir "$WORK/wheels" --first-party-dir "$WORK/first-party" \
        --dataplane-checksum "$WORK/dataplane/SHA256SUMS" --debs-dir "$WORK/os/debs" \
        --sbom-dir "$WORK/sbom" --out "$WORK/unsigned/$version" --test-only
done
variant=normal
input="$WORK/unsigned"
if [[ "${QUALIFICATION_SCENARIO:-alongside}" == migration-failure ]]; then
    variant=migration-failure
    "$WORK/runtime/bin/python" -B e2e/native-install/fault_bundle.py "$WORK/unsigned" "$WORK/fault-unsigned"
    input="$WORK/fault-unsigned"
fi
python e2e/native-install/qualification_artifacts.py sign "$input" "$WORK/qualified" --snapshot "$SNAPSHOT" --variant "$variant"
python e2e/native-install/qualification_artifacts.py verify "$WORK/qualified" --variant "$variant"
