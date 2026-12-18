"""Native MCP lock integrity tests; no runtime installation or SDK import."""
import hashlib
import importlib.util
from pathlib import Path
import re
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
VERIFIER = ROOT / "scripts/native-install/build/verify-mcp-lock.py"
spec = importlib.util.spec_from_file_location("native_mcp_lock_verifier", VERIFIER)
verifier = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = verifier
spec.loader.exec_module(verifier)
HASH = "a" * 64
OTHER = "b" * 64


def entry(name, version, digest=HASH):
    return f"{name}=={version} --hash=sha256:{digest}\n"


@pytest.fixture
def files(tmp_path):
    base = tmp_path / "runtime.lock.txt"
    opt = tmp_path / "mcp-native.lock.txt"
    source = tmp_path / "requirements-mcp.txt"
    base.write_text(entry("anyio", "4.16.0"))
    source.write_text("mcp==2.3.0\n")
    def optional(text):
        opt.write_text("# native-base-sha256: " + hashlib.sha256(base.read_bytes()).hexdigest()
                       + "\n" + text)
    optional(entry("anyio", "4.16.0") + entry("mcp", "2.3.0"))
    return base, opt, source, optional


def test_real_optional_lock_is_pinned_and_bound():
    path = ROOT / "requirements/mcp-native.lock.txt"
    pins = verifier.read_lock(path)
    assert len(re.findall(r"(?m)^# native-base-sha256: [0-9a-f]{64}$", path.read_text())) == 1
    direct = (ROOT / "requirements-mcp.txt").read_text().splitlines()
    assert f"mcp=={pins['mcp'].version}" in direct
    assert pins["mcp"].version == pins["mcp-types"].version
    assert not pins.keys() & {"pytest", "datarelay-dataplane", "datarelay-onprem-security"}


def test_compatible_shared_pins(files):
    base, opt, source, _ = files
    assert verifier.verify(base, opt, source) == (1, 1)


def test_stale_base_rejected(files):
    base, opt, source, _ = files
    base.write_text(base.read_text() + "# changed\n")
    with pytest.raises(ValueError, match="base lock changed"):
        verifier.verify(base, opt, source)


@pytest.mark.parametrize("shared", [entry("anyio", "4.15.0"),
                                    entry("anyio", "4.16.0", OTHER)])
def test_shared_pin_or_hash_change_rejected(files, shared):
    base, opt, source, optional = files
    optional(shared + entry("mcp", "2.3.0"))
    with pytest.raises(ValueError, match="changes a native base"):
        verifier.verify(base, opt, source)


def test_wrong_sdk_pin_rejected(files):
    base, opt, source, optional = files
    optional(entry("anyio", "4.16.0") + entry("mcp", "2.3.1"))
    with pytest.raises(ValueError, match="does not match"):
        verifier.verify(base, opt, source)


@pytest.mark.parametrize("extra", ["unlocked>=1\n", "unhashed==1\n",
                                  entry("MCP", "2.3.0"),
                                  entry("pytest", "9.0.0")])
def test_bad_optional_entries_rejected(files, extra):
    base, opt, source, optional = files
    optional(entry("anyio", "4.16.0") + entry("mcp", "2.3.0") + extra)
    with pytest.raises(ValueError):
        verifier.verify(base, opt, source)
