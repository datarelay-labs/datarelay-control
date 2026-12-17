#!/usr/bin/env python3
"""Check component inventory against the exact hashed runtime lock."""
from pathlib import Path
import json
import os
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


# Owner removed first-party license metadata remediation from the Control
# roadmap. This exact, already pinned input set is admitted only for
# private disposable runtime tests. No SPDX values are synthesized.
FIXTURE_PY = {"datarelay-onprem-security": "0.10.0.dev0"}
FIXTURE_NPM = {"@datarelay-labs/"+name: "0.1.0-rc.50" for name in (
    "auth-ui", "foundation", "foundation-cli", "icons", "product-shell",
    "system-admin-ui", "system-contracts", "testkit", "tokens", "ui")}


def hosted_fixture_context(commit=None):
    sha=os.environ.get("GITHUB_SHA","")
    ref=os.environ.get("GITHUB_REF","")
    # Match the exact private native qualification workflow lanes. The
    # integrated candidate is admitted only by explicit manual dispatch.
    lane=(ref=="refs/heads/feat/control-native-install-20261212"
          or (ref=="refs/heads/integration/control-native-mcp-rust-20261217"
              and os.environ.get("GITHUB_EVENT_NAME")=="workflow_dispatch"))
    return (os.environ.get("RUNNER_ENVIRONMENT")=="github-hosted"
            and os.environ.get("GITHUB_REPOSITORY")=="datarelay-labs/datarelay-control"
            and lane
            and re.fullmatch(r"[0-9a-f]{40}",sha) is not None
            and (commit is None or commit==sha)
            and os.environ.get("GITHUB_RUN_ID","").isdecimal()
            and os.environ.get("GITHUB_RUN_ATTEMPT","").isdecimal())


def npm_name(x):
    return (x.get("group","")+"/" if x.get("group") and not x["name"].startswith("@") else "")+x["name"]


def validate(lock: Path, out: Path, *, test_only=False) -> dict:
    if test_only and not hosted_fixture_context():
        raise ValueError("test-only inventory admission requires hosted qualification lane")
    pins = locked(lock)
    py = json.loads((out / "python.cdx.json").read_text())["components"]
    licenses = json.loads((out / "python-licenses.json").read_text())
    npm = json.loads((out / "npm.cdx.json").read_text())["components"]
    versions = {canonicalize_name(x["name"]): x["version"] for x in py}
    installed = {canonicalize_name(x["name"]): x["version"] for x in licenses}
    coverage_ok = versions == pins == installed and len(py)==len(versions) and len(licenses)==len(installed)
    missing_py = sorted(x["name"] for x in licenses if not x.get("license"))
    missing_npm = sorted(
        npm_name(x)
        for x in npm if not x.get("licenses")
    )
    # No relaxation for changed versions, new missing packages, or any
    # lock mismatch. The strict release verdict stays independent.
    fixture_ok = (coverage_ok and all(FIXTURE_PY.get(canonicalize_name(x["name"]))==x["version"]
                  for x in licenses if not x.get("license"))
                  and all(FIXTURE_NPM.get(npm_name(x))==x["version"] for x in npm if not x.get("licenses")))
    result = {
        "test_only":test_only,
        "private_fixture_admitted":bool(test_only and fixture_ok),
        "release_eligible":False,
        "python_lock_coverage": coverage_ok,
        "python_components": len(py), "npm_components": len(npm),
        "unknown_python_licenses": missing_py, "unknown_npm_licenses": missing_npm,
        "component_inventory_qualified": coverage_ok and not missing_py and not missing_npm,
        "scope": "Python and npm metadata; Rust policy checked separately; OS/deb and release approval not qualified",
    }
    (out / "component-inventory-validation.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


if __name__ == "__main__":
    if len(sys.argv) not in (3,4) or (len(sys.argv)==4 and sys.argv[3]!="--test-only"):
        raise SystemExit(2)
    test_only=len(sys.argv)==4
    result = validate(Path(sys.argv[1]), Path(sys.argv[2]),test_only=test_only)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if (result["private_fixture_admitted"] if test_only
                           else result["component_inventory_qualified"]) else 1)
