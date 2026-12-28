#!/usr/bin/env python3
"""Stage the native bundle's complete runtime lock, wheels and optional MCP files.

Build-time only: consumes the committed source staging tree and prebuilt wheels.
No target-host writes, service activation, client enrollment or database DDL.
"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import sys

from packaging.tags import sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename

FIRST_PARTY = {"datarelay-dataplane", "datarelay-onprem-security"}
MCP_FILES = (
    "packaging/native/mcp/schema-v1.sql",
    "packaging/native/mcp/datarelay-control-api.service.d/50-native-mcp.conf",
)


def pins(path: Path):
    """Keep exact pinned versions and every permitted hash, without comments."""
    rows = {}
    for line in path.read_text(encoding="utf-8").replace("\\\n", " ").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        req, *hashes = re.split(r"\s+--hash=", line)
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.+!-]+)", req.strip())
        if not match or not hashes or any(not re.fullmatch(r"sha256:[0-9a-f]{64}", h.strip()) for h in hashes):
            raise ValueError("invalid native dependency lock")
        name = canonicalize_name(match[1])
        if name in rows:
            raise ValueError("duplicate native dependency")
        rows[name] = (match[2], frozenset(h.strip() for h in hashes))
    if not rows:
        raise ValueError("empty native dependency lock")
    return rows


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def stage(source: Path, wheel_dirs: list[Path], first_party_dir: Path,
          out: Path, *, with_mcp: bool = False) -> dict[str, int]:
    base = source / "requirements/runtime.lock.txt"
    selected = pins(base)
    base_count = len(selected)
    artifacts = {}
    if with_mcp:
        optional = source / "requirements/mcp-native.lock.txt"
        verifier = source / "scripts/native-install/build/verify-mcp-lock.py"
        subprocess.run([sys.executable, str(verifier), "--base", str(base),
                        "--optional", str(optional), "--source",
                        str(source / "requirements-mcp.txt")], check=True)
        for name, pin in pins(optional).items():
            if name in selected and selected[name] != pin:
                raise ValueError("optional dependency changes native base")
            selected[name] = pin
        for rel in MCP_FILES:
            path = source / rel
            if not path.is_file() or path.is_symlink():
                raise ValueError("missing optional MCP artifact")
            artifacts[rel] = path
    added = len(selected) - base_count
    if FIRST_PARTY & selected.keys() or ("mcp" in selected) != with_mcp:
        raise ValueError("invalid native runtime profile")
    supported_tags = set(sys_tags())
    chosen = {}
    for path in sorted(first_party_dir.glob("*.whl")):
        if path.is_symlink() or not path.is_file():
            raise ValueError("invalid first-party artifact")
        name, version, _, tags = parse_wheel_filename(path.name)
        if name not in FIRST_PARTY or name in chosen or not tags & supported_tags:
            raise ValueError("unexpected or incompatible first-party wheel")
        selected[name] = (str(version), frozenset({digest(path)}))
        chosen[name] = path
    if set(chosen) != FIRST_PARTY:
        raise ValueError("both first-party wheels required")
    for directory in wheel_dirs:
        for path in sorted(directory.glob("*.whl")):
            if path.is_symlink() or not path.is_file():
                raise ValueError("invalid wheelhouse artifact")
            name, version, _, tags = parse_wheel_filename(path.name)
            if name in FIRST_PARTY or name not in selected or not tags & supported_tags:
                continue
            pin, hashes = selected[name]
            if str(version) != pin or digest(path) not in hashes:
                continue
            if name in chosen and chosen[name].name != path.name:
                raise ValueError("ambiguous compatible wheel for " + name)
            chosen[name] = path
    if selected.keys() != chosen.keys():
        raise ValueError("missing hash-matched wheels: " + ", ".join(sorted(selected.keys() - chosen.keys())))
    # All inputs validated before creating the output directory. The caller
    # includes this component in the existing signed-bundle/SBOM pipeline.
    out.mkdir(parents=True, exist_ok=False)
    wheelhouse = out / "wheelhouse"
    wheelhouse.mkdir()
    for name, path in sorted(chosen.items()):
        destination = wheelhouse / path.name
        shutil.copyfile(path, destination)
        if digest(destination) not in selected[name][1]:
            raise ValueError("wheel changed during staging")
    lock = out / "runtime.lock.txt"
    lock.write_text("".join(
        f"{name}=={version} " + " ".join("--hash=" + h for h in sorted(hashes)) + "\n"
        for name, (version, hashes) in sorted(selected.items())
    ), encoding="utf-8")
    for rel, path in artifacts.items():
        destination = out / "release" / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
    return {"base": base_count, "additional": added, "first_party": len(FIRST_PARTY),
            "total": len(selected)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--wheel-dir", type=Path, action="append", required=True)
    parser.add_argument("--first-party-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--with-mcp", action="store_true", help="include optional artifacts, not activate MCP")
    args = parser.parse_args()
    try:
        counts = stage(args.source, args.wheel_dir, args.first_party_dir, args.out, with_mcp=args.with_mcp)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(2, f"Runtime profile staging failed: {exc}\n")
    print("NATIVE_RUNTIME_PROFILE=PASS", " ".join(f"{k}={v}" for k, v in counts.items()))


if __name__ == "__main__":
    main()
