# Building the Rust data plane

The CPU-bound data plane (JSONPath, JSONata, regex, mapping and per-route
processing) is Rust code in the `native/` Cargo workspace. It reaches the Python
control plane as the `datarelay-dataplane` package (PyO3 extension
`datarelay_dataplane._native`, built from `native/crates/drc-py` with maturin).
`app/runtime/dataplane.py` imports it unconditionally: there is no Python
fallback, so every environment that runs the app needs the compiled package.

## Prerequisites for source builds

- CPython 3.12+ (the wheel is `abi3`, compatible with 3.12 and later).
- Rust via [rustup](https://rustup.rs). `native/rust-toolchain.toml` pins the
  exact toolchain (with `rustfmt` and `clippy`); rustup installs it on first use.
- A C linker (`gcc` or `cc`), as for any Rust build.

Docker image builds and the offline package need none of this on the host: the
images compile the data plane in a builder stage.

## Install paths

| Path | How the data plane is built |
|------|-----------------------------|
| `pip install -r requirements.txt` (developers, CI) | `./native/crates/drc-py` entry; pip builds it through maturin's PEP 517 backend (release profile). |
| `docker/Dockerfile.api` | `dataplane` stage (pinned `rust:<version>-slim-bookworm` toolchain + maturin) builds the wheel; the runtime stage installs only the wheel and carries no Rust toolchain. |
| `docker/Dockerfile.pytest-runner` | Same builder stage; rebuild the image after changing `native/`. |
| Offline package (`scripts/build-offline-package.sh`) | Ships the API image; records the wheel checksum (`checksums/DATAPLANE-WHEEL.SHA256SUMS`) and the Rust license inventory (`licenses/THIRD_PARTY_RUST_CRATES.json`). |

After changing Rust code in a developer virtualenv, rerun
`pip install -r requirements.txt` (or `pip install ./native/crates/drc-py`) to
rebuild the extension.

## Commands

```bash
bash scripts/native/check-workspace.sh            # cargo fmt --check, clippy -D warnings, cargo test
bash scripts/native/build-wheel.sh --smoke        # wheel in native/dist + import in a clean venv
python3 scripts/native/license-inventory.py --check --format markdown   # shipped third-party crates
```

`build-wheel.sh` uses `maturin` from `PATH` (or `MATURIN=...`); install it with
`pip install maturin==1.16.0` to match CI and the Docker builder.

New crates only need to be added to `native/Cargo.toml` and depended on by
`drc-py`; no build script, Dockerfile or workflow changes are required.

## CI and release gates

- `.github/workflows/native-dataplane.yml` runs the workspace checks, builds and
  imports the wheel, performs a source install via `requirements.txt` and checks
  third-party licenses on every pull request.
- Every workflow that runs `pip install -r requirements.txt` first uses
  `.github/actions/setup-native-toolchain` (pinned toolchain + Cargo cache).
- `docker-validate.yml` builds the API image `dataplane` stage and the pytest
  runner image.
- `.engineering/tests.yaml` scenarios `RUST-NATIVE-WORKSPACE` and
  `RUST-NATIVE-DATAPLANE-PACKAGING` are release gates.

## Bumping the toolchain

Change `channel` in `native/rust-toolchain.toml` and `ARG RUST_VERSION` in both
Dockerfiles together; `tests/test_native_dataplane_build_contract.py` fails if
they differ. The maturin pin lives in both Dockerfiles (`MATURIN_VERSION`) and in
`native-dataplane.yml`.
