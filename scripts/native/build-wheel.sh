#!/usr/bin/env bash
# Build the datarelay-dataplane wheel (Rust data plane + PyO3 bindings).
#
# The wheel is an abi3 (CPython >= 3.12) release build of
# native/crates/drc-py, which links every data-plane crate it depends on, so
# new workspace crates need no change here.
#
# Usage: scripts/native/build-wheel.sh [--out DIR] [--smoke] [--compatibility TAG]
#   --out DIR  output directory (default: native/dist). Existing
#              datarelay_dataplane-*.whl files in DIR are replaced.
#   --smoke    install the wheel into a throwaway virtualenv and import it.
# Environment:
#   MATURIN  maturin executable (default: maturin on PATH, else "PYTHON -m maturin")
#   PYTHON   CPython >= 3.12 interpreter used for the build (default: python3)
# Output: DIR/datarelay_dataplane-<version>-*.whl and DIR/SHA256SUMS.
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
OUT="$ROOT/native/dist"
SMOKE=0
COMPATIBILITY=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --out) [[ $# -ge 2 && -n "$2" ]] || exit 2; OUT="$2"; shift 2 ;;
    --smoke) SMOKE=1; shift ;;
    --compatibility)
      [[ $# -ge 2 && "$2" == manylinux_2_34 ]] || { echo "ERROR: expected manylinux_2_34" >&2; exit 2; }
      COMPATIBILITY=(--compatibility "$2"); shift 2 ;;
    *) echo "ERROR: unknown argument '$1'" >&2; exit 2 ;;
  esac
done

PYTHON="${PYTHON:-python3}"
"$PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' || {
  echo "ERROR: $PYTHON is older than Python 3.12 (datarelay-dataplane targets abi3-py312)." >&2
  exit 2
}
command -v cargo >/dev/null 2>&1 || {
  echo "ERROR: cargo not found. Install rustup (https://rustup.rs); native/rust-toolchain.toml selects the pinned toolchain." >&2
  exit 2
}
if [[ -n "${MATURIN:-}" ]]; then
  read -r -a maturin_cmd <<<"$MATURIN"
elif command -v maturin >/dev/null 2>&1; then
  maturin_cmd=(maturin)
else
  maturin_cmd=("$PYTHON" -m maturin)
fi

mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)"
rm -f "$OUT"/datarelay_dataplane-*.whl "$OUT/SHA256SUMS"

# Run from native/ so rustup resolves native/rust-toolchain.toml.
cd "$ROOT/native"
"${maturin_cmd[@]}" build --release --locked "${COMPATIBILITY[@]}" \
  --manifest-path crates/drc-py/Cargo.toml \
  --interpreter "$PYTHON" \
  --out "$OUT"

shopt -s nullglob
wheels=("$OUT"/datarelay_dataplane-*.whl)
if [[ ${#wheels[@]} -ne 1 ]]; then
  echo "ERROR: expected exactly one datarelay_dataplane wheel in $OUT, found ${#wheels[@]}" >&2
  exit 1
fi
(cd "$OUT" && sha256sum "$(basename "${wheels[0]}")" >SHA256SUMS)
echo "[native] wheel: ${wheels[0]}"
cat "$OUT/SHA256SUMS"

if [[ "$SMOKE" == "1" ]]; then
  venv="$(mktemp -d)"
  trap 'rm -rf "$venv"' EXIT
  "$PYTHON" -m venv "$venv"
  "$venv/bin/python" -m pip install --disable-pip-version-check --no-input --no-index --only-binary=:all: --quiet "${wheels[0]}"
  # Run outside the source tree so the installed wheel, not native/, is imported.
  (cd "$venv" && "$venv/bin/python" -I -c 'import datarelay_dataplane as d; print("[native] import OK: datarelay_dataplane", d.__version__, d._native.__file__)')
fi
