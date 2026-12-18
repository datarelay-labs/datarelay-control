#!/usr/bin/env bash
# Component inventory preparation; OS/deb inventory and distribution approval are separate.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)"
[[ $# -eq 3 || ( $# -eq 4 && "$4" == --test-only ) ]] || { echo "Usage: $0 COMPLETE_LOCK RUNTIME_PYTHON NEW_OUTPUT_DIR" >&2; exit 2; }
LOCK="$(realpath "$1")"
RUNTIME_PYTHON="$(realpath -s "$2")"
[[ -f "$LOCK" && -x "$RUNTIME_PYTHON" ]] || exit 2
TOOLS="${DRC_SBOM_TOOLS:-}"
[[ -n "$TOOLS" && -x "$TOOLS/cyclonedx-py" && -x "$TOOLS/pip-licenses" ]] || { echo "Set DRC_SBOM_TOOLS to the pinned tooling venv bin directory" >&2; exit 2; }
[[ "$("$TOOLS/cyclonedx-py" --version)" == 7.2.1 && "$("$TOOLS/pip-licenses" --version)" == "pip-licenses 5.0.0" ]] || exit 2
mkdir -- "$3"
OUT="$(cd -- "$3" && pwd)"
"$TOOLS/cyclonedx-py" requirements "$LOCK" --output-reproducible -o "$OUT/python.cdx.json"
"$TOOLS/pip-licenses" --python "$RUNTIME_PYTHON" --format json > "$OUT/python-licenses-legacy.json"
"$RUNTIME_PYTHON" "$ROOT/scripts/native-install/build/python-license-inventory.py" > "$OUT/python-licenses.json"
(cd "$ROOT/frontend" && npm sbom --package-lock-only --sbom-format cyclonedx --sbom-type application) > "$OUT/npm.cdx.json"
python3 "$ROOT/scripts/native/license-inventory.py" --check --output "$OUT/THIRD_PARTY_RUST_CRATES.json"
# Strict by default; only the disposable hosted fixture lane may request
# its separate, non-release admission verdict.
"$RUNTIME_PYTHON" "$ROOT/scripts/native-install/build/verify-sbom.py" "$LOCK" "$OUT" "${@:4}"
