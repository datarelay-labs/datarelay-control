#!/usr/bin/env python3
"""Stage the canonical backend digest inputs from a committed source tree.

This is a build artifact, not an installer. Never copy untracked files or
generated native binaries from a working directory into a release source tree.
"""
from __future__ import annotations

import argparse
import importlib.util
import io
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DIGEST_INPUTS = ("app", "alembic", "alembic.ini", "requirements.txt", "native", "docker/Dockerfile.api")


def git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(repo), *args])


def stage(repo: Path, commit: str, output: Path) -> dict:
    # Resolve first; the archive command never receives an option or a moving ref.
    sha = git(repo, "rev-parse", "--verify", "--end-of-options", commit + "^{commit}").decode().strip()
    if len(sha) != 40 or any(c not in "0123456789abcdef" for c in sha):
        raise ValueError("expected a full SHA-1 commit identity")
    archive = git(repo, "archive", "--format=tar", sha, "--", *DIGEST_INPUTS)
    output.mkdir(parents=True, exist_ok=False)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        # Only ordinary files and directories participate in the canonical digest.
        if any(not (m.isfile() or m.isdir()) for m in tar.getmembers()):
            raise ValueError("unexpected non-regular archive member")
        tar.extractall(output, filter="data")
    spec = importlib.util.spec_from_file_location("staged_build_identity", output / "app/build_identity.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("missing staged identity module")
    module = importlib.util.module_from_spec(spec)
    # Execute the trusted committed identity module without generating bytecode
    # in the release tree (pyc embeds the staging path and breaks reproducibility).
    source_path = output / "app/build_identity.py"
    exec(compile(source_path.read_bytes(), str(source_path), "exec"), module.__dict__)
    if tuple(module._BUILD_DIGEST_PATHS) != DIGEST_INPUTS:
        raise ValueError("canonical digest inputs have changed; update packaging contract")
    digest = module.compute_build_source_digest(output)
    module.write_build_identity(
        git_sha=sha, git_dirty=False, source_digest=digest,
        worktree="native-release",
        built_at=git(repo, "show", "-s", "--format=%cI", sha).decode().strip(),
        destination=output / "app/BUILD_IDENTITY.json",
    )
    if module.compute_build_source_digest(output) != digest:
        raise RuntimeError("staged identity is not stable")
    return {"git_sha": sha, "source_digest": digest}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    result = stage(ROOT, args.commit, args.out.resolve())
    print(f"STAGED_GIT_SHA={result['git_sha']}")
    print(f"STAGED_SOURCE_DIGEST={result['source_digest']}")


if __name__ == "__main__":
    main()
