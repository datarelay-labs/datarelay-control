"""Ensure native runtime dependencies do not drift from the product contract."""
from pathlib import Path
import re

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]


def runtime_requirements(path):
    result = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "./")):
            continue
        req = Requirement(line)
        name = canonicalize_name(req.name)
        if name == "pytest":
            continue
        value = (frozenset(req.extras), str(req.specifier), str(req.marker))
        assert name not in result or result[name] == value, name
        result[name] = value
    return result


def test_native_runtime_input_matches_product():
    assert runtime_requirements(ROOT / "requirements/runtime.in") == runtime_requirements(
        ROOT / "requirements.txt"
    )
    text = (ROOT / "requirements/runtime.in").read_text()
    assert not any(line.strip().startswith("./") for line in text.splitlines())
    assert not re.search(r"(?m)^pytest(?:[<=>~!\s]|$)", text)


def test_native_lock_pins_and_hashes_every_requirement():
    path = ROOT / "requirements/runtime.lock.txt"
    entries = []
    for line in path.read_text().replace("\\\n", " ").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        entries.append(line)
    names = set()
    for entry in entries:
        requirement, *hashes = re.split(r"\s+--hash=", entry)
        assert hashes and all(re.fullmatch(r"sha256:[0-9a-f]{64}", h.strip()) for h in hashes)
        parsed = Requirement(requirement.strip())
        specs = list(parsed.specifier)
        assert len(specs) == 1 and specs[0].operator == "==" and "*" not in specs[0].version
        name = canonicalize_name(parsed.name)
        assert name not in names, name
        names.add(name)
    assert set(runtime_requirements(ROOT / "requirements/runtime.in")) <= names
    assert not names & {"pytest", "datarelay-dataplane", "datarelay-onprem-security"}
