#!/usr/bin/env python3
"""Check component inventory against the exact hashed runtime lock."""
from pathlib import Path
import json
import re
import sys

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


def locked(path: Path) -> dict[str, str]:
    rows = {}
    for line in path.read_text().replace("\\\n", " ").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        req = Requirement(re.split(r"\s+--hash=", line)[0].strip())
        pins = list(req.specifier)
        if len(pins) != 1 or pins[0].operator != "==" or "*" in pins[0].version:
            raise ValueError("expected exact version pins")
        name = canonicalize_name(req.name)
        if name in rows:
            raise ValueError(f"duplicate lock entry: {name}")
        rows[name] = pins[0].version
    return rows


def validate(lock: Path, out: Path) -> dict:
    pins = locked(lock)
    py = json.loads((out / "python.cdx.json").read_text())["components"]
    licenses = json.loads((out / "python-licenses.json").read_text())
    npm = json.loads((out / "npm.cdx.json").read_text())["components"]
    versions = {canonicalize_name(x["name"]): x["version"] for x in py}
    installed = {canonicalize_name(x["name"]): x["version"] for x in licenses}
    coverage_ok = versions == pins == installed
    missing_py = sorted(x["name"] for x in licenses if not x.get("license"))
    missing_npm = sorted(
        (x.get("group", "") + "/" if x.get("group") and not x["name"].startswith("@") else "") + x["name"]
        for x in npm if not x.get("licenses")
    )
    result = {
        "python_lock_coverage": coverage_ok,
        "python_components": len(py), "npm_components": len(npm),
        "unknown_python_licenses": missing_py, "unknown_npm_licenses": missing_npm,
        "component_inventory_qualified": coverage_ok and not missing_py and not missing_npm,
        "scope": "Python and npm metadata; Rust policy checked separately; OS/deb and release approval not qualified",
    }
    (out / "component-inventory-validation.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(2)
    result = validate(Path(sys.argv[1]), Path(sys.argv[2]))
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["component_inventory_qualified"] else 1)
