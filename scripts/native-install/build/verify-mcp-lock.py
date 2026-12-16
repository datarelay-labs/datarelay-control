#!/usr/bin/env python3
"""Verify the optional MCP lock without importing or installing the product."""
import argparse
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re


@dataclass(frozen=True)
class Pin:
    version: str
    hashes: frozenset[str]


def read_lock(path: Path) -> dict[str, Pin]:
    result = {}
    for entry in path.read_text(encoding="utf-8").replace("\\\n", " ").splitlines():
        entry = entry.strip()
        if not entry or entry.startswith("#"):
            continue
        requirement, *hashes = re.split(r"\s+--hash=", entry)
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.+!-]+)", requirement.strip())
        if not match or not hashes or any(not re.fullmatch(r"sha256:[0-9a-f]{64}", h.strip()) for h in hashes):
            raise ValueError("unpinned or unhashed native dependency")
        name = re.sub(r"[-_.]+", "-", match[1]).lower()
        if name in result:
            raise ValueError("duplicate native dependency")
        result[name] = Pin(match[2], frozenset(h.strip() for h in hashes))
    if not result:
        raise ValueError("empty native lock")
    return result


def verify(base: Path, optional: Path, source: Path) -> tuple[int, int]:
    expected = hashlib.sha256(base.read_bytes()).hexdigest()
    headers = re.findall(r"(?m)^# native-base-sha256: ([0-9a-f]{64})$", optional.read_text())
    if headers != [expected]:
        raise ValueError("native base lock changed; regenerate and qualify the optional lock")
    base_pins, optional_pins = read_lock(base), read_lock(optional)
    shared = base_pins.keys() & optional_pins.keys()
    if any(base_pins[name] != optional_pins[name] for name in shared):
        raise ValueError("optional dependency changes a native base pin or hash")
    direct = [line.strip() for line in source.read_text().splitlines()
              if line.strip() and not line.lstrip().startswith("#")]
    if len(direct) != 1 or not re.fullmatch(r"mcp==[0-9]+\.[0-9]+\.[0-9]+", direct[0]):
        raise ValueError("explicit MCP SDK pin required")
    if "mcp" not in optional_pins or optional_pins["mcp"].version != direct[0].split("==")[1]:
        raise ValueError("optional SDK lock does not match the source pin")
    if optional_pins.keys() & {"pytest", "datarelay-dataplane", "datarelay-onprem-security"}:
        raise ValueError("optional lock must not replace product or test wheels")
    return len(shared), len(optional_pins.keys() - base_pins.keys())


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parents[3]
    parser.add_argument("--base", type=Path, default=root / "requirements/runtime.lock.txt")
    parser.add_argument("--optional", type=Path, default=root / "requirements/mcp-native.lock.txt")
    parser.add_argument("--source", type=Path, default=root / "requirements-mcp.txt")
    args = parser.parse_args()
    try:
        shared, added = verify(args.base, args.optional, args.source)
    except (OSError, ValueError) as exc:
        print(f"NATIVE_MCP_LOCK=FAIL: {exc}")
        return 2
    print(f"NATIVE_MCP_LOCK=PASS shared={shared} additional={added}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
