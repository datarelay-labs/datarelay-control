"""Build/packaging contract for the Rust data plane (datarelay-dataplane).

Static checks that every install path (requirements.txt, Docker images, CI
workflows, Engineering System config) builds and ships the native data plane
with the pinned toolchain, plus a runtime check that the installed package is
the compiled extension.
"""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
NATIVE_REQUIREMENT = "./native/crates/drc-py"
DOCKERFILES = ("docker/Dockerfile.api", "docker/Dockerfile.pytest-runner")
SETUP_ACTION = "./.github/actions/setup-native-toolchain"


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _pinned_toolchain() -> str:
    data = tomllib.loads(_read("native/rust-toolchain.toml"))
    channel = data["toolchain"]["channel"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", channel), "pin an exact stable release, not a moving channel"
    assert {"rustfmt", "clippy"} <= set(data["toolchain"]["components"])
    return channel


def _dockerfile_arg(text: str, name: str) -> str:
    match = re.search(rf"^ARG {name}=(\S+)$", text, re.MULTILINE)
    assert match, f"missing ARG {name}"
    return match.group(1)


def test_requirements_install_dataplane_from_source_checkout() -> None:
    lines = [line.strip() for line in _read("requirements.txt").splitlines()]
    assert lines.count(NATIVE_REQUIREMENT) == 1
    pyproject = tomllib.loads(_read("native/crates/drc-py/pyproject.toml"))
    assert pyproject["project"]["name"] == "datarelay-dataplane"
    assert pyproject["build-system"]["build-backend"] == "maturin"
    assert pyproject["tool"]["maturin"]["module-name"] == "datarelay_dataplane._native"


def test_toolchain_and_maturin_pins_are_consistent() -> None:
    channel = _pinned_toolchain()
    maturin_versions = set()
    for rel in DOCKERFILES:
        text = _read(rel)
        assert _dockerfile_arg(text, "RUST_VERSION") == channel, rel
        assert "FROM rust:${RUST_VERSION}-slim-bookworm AS rust-toolchain" in text, rel
        assert "RUSTUP_TOOLCHAIN=${RUST_VERSION}" in text, rel
        maturin_versions.add(_dockerfile_arg(text, "MATURIN_VERSION"))
    workflow = yaml.safe_load(_read(".github/workflows/native-dataplane.yml"))
    maturin_versions.add(str(workflow["env"]["MATURIN_VERSION"]))
    assert len(maturin_versions) == 1, maturin_versions


def test_docker_images_build_wheel_in_builder_stage_only() -> None:
    for rel in DOCKERFILES:
        text = _read(rel)
        stages = re.split(r"^FROM ", text, flags=re.MULTILINE)
        builder = next(stage for stage in stages if " AS dataplane" in stage.splitlines()[0])
        runtime = stages[-1]
        assert "bash scripts/native/build-wheel.sh --out /out/dist" in builder, rel
        assert "COPY native ./native" in builder, rel
        # The final image installs the prebuilt wheel and never compiles Rust.
        for forbidden in ("cargo", "rustup", "maturin", "rust-toolchain"):
            assert forbidden not in runtime, (rel, forbidden)
        assert f"grep -vxF '{NATIVE_REQUIREMENT}' requirements.txt" in runtime, rel
        assert "datarelay_dataplane-*.whl" in runtime, rel
        assert "sha256sum -c SHA256SUMS" in runtime, rel
        assert "import datarelay_dataplane" in runtime, rel
    api = _read("docker/Dockerfile.api")
    assert "license-inventory.py --check" in api
    ignore = _read(".dockerignore").splitlines()
    assert "native/target" in ignore
    assert "native/crates/*/python/**/*.so" in ignore


def test_every_workflow_requirements_install_sets_up_rust_first() -> None:
    workflows = sorted((ROOT / ".github/workflows").glob("*.yml"))
    checked = 0
    for path in workflows:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_id, job in (document.get("jobs") or {}).items():
            steps = job.get("steps") or []
            setup_index = next(
                (i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith(SETUP_ACTION)),
                None,
            )
            for index, step in enumerate(steps):
                run = str(step.get("run", ""))
                if re.search(r"pip install[^\n]*-r requirements\.txt", run):
                    checked += 1
                    assert setup_index is not None and setup_index < index, f"{path.name}:{job_id}"
                    assert steps[setup_index].get("if") == step.get("if"), f"{path.name}:{job_id}"
    assert checked >= 8


def test_native_changes_trigger_required_backend_checks() -> None:
    for changed in ("native/crates/drc-core/src/lib.rs", "native/Cargo.lock", "scripts/native/build-wheel.sh"):
        proc = subprocess.run(
            ["bash", str(ROOT / "scripts/ci/detect-required-check-paths.sh"), "--files", changed],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        assert "backend=true" in proc.stdout.splitlines(), (changed, proc.stdout)


def test_native_ci_workflow_runs_fmt_clippy_test_and_wheel() -> None:
    workflow = _read(".github/workflows/native-dataplane.yml")
    for step in ("check-workspace.sh fmt", "check-workspace.sh clippy", "check-workspace.sh test"):
        assert step in workflow
    assert "build-wheel.sh --out dist-native --smoke" in workflow
    assert "dtolnay/rust-toolchain" in _read(".github/actions/setup-native-toolchain/action.yml")
    checks = _read("scripts/native/check-workspace.sh")
    assert "cargo fmt --all --check" in checks
    assert "cargo clippy --workspace --all-targets --locked -- -D warnings" in checks
    assert "cargo test --workspace --locked" in checks


def test_engineering_system_registers_native_paths_and_gates() -> None:
    tests = yaml.safe_load(_read(".engineering/tests.yaml"))
    project = yaml.safe_load(_read(".engineering/project.yaml"))
    assert "native/**" in tests["paths"]
    assert set(tests["paths"]["native/**"]["domains"]) <= set(project["domains"])
    scenarios = {scenario["id"]: scenario for scenario in tests["scenarios"]}
    assert scenarios["RUST-NATIVE-WORKSPACE"]["release_gate"] is True
    assert scenarios["RUST-NATIVE-DATAPLANE-PACKAGING"]["release_gate"] is True
    assert ".github/workflows/native-dataplane.yml" in project["engineering_system"]["native_ci_workflows"]


def test_installed_dataplane_is_the_compiled_extension() -> None:
    import datarelay_dataplane

    native_file = Path(datarelay_dataplane._native.__file__)
    assert native_file.suffix == ".so"
    assert datarelay_dataplane.__version__

def test_release_wheel_policy_is_explicit() -> None:
    workflow = yaml.safe_load(_read(".github/workflows/native-dataplane.yml"))
    wheel = workflow["jobs"]["dataplane-wheel"]
    assert wheel["runs-on"] == "ubuntu-24.04"
    commands = "\n".join(step.get("run", "") for step in wheel["steps"])
    assert "--compatibility manylinux_2_34" in commands
    assert "auditwheel show" in commands
    assert "sha256sum -c SHA256SUMS" in commands
    assert "cp312-abi3-manylinux_2_34_x86_64.whl" in commands
