#!/usr/bin/env bash
# Static checks and tests for the Rust data-plane workspace (native/).
#
# Runs, in order: cargo fmt --check, cargo clippy (warnings are errors) and
# cargo test over every workspace member. New crates added to
# native/Cargo.toml are picked up automatically.
#
# Usage: scripts/native/check-workspace.sh [fmt|clippy|test ...]
#   With no arguments all three steps run.
# Environment:
#   CARGO_BUILD_JOBS  optional parallelism limit (for shared hosts).
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
NATIVE="$ROOT/native"

command -v cargo >/dev/null 2>&1 || {
  echo "ERROR: cargo not found. Install rustup (https://rustup.rs); the toolchain pinned in native/rust-toolchain.toml is selected automatically." >&2
  exit 2
}

steps=("$@")
if [[ ${#steps[@]} -eq 0 ]]; then
  steps=(fmt clippy test)
fi

cd "$NATIVE"
echo "[native] toolchain: $(rustc --version)"
for step in "${steps[@]}"; do
  case "$step" in
    fmt)
      echo "[native] cargo fmt --all --check"
      cargo fmt --all --check
      ;;
    clippy)
      echo "[native] cargo clippy --workspace --all-targets --locked -- -D warnings"
      cargo clippy --workspace --all-targets --locked -- -D warnings
      ;;
    test)
      echo "[native] cargo test --workspace --locked"
      cargo test --workspace --locked
      ;;
    *)
      echo "ERROR: unknown step '$step' (expected fmt, clippy or test)" >&2
      exit 2
      ;;
  esac
done
echo "[native] OK: ${steps[*]}"
