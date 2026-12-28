"""The ordinary backend suite must not require the isolated MCP SDK."""
import subprocess
import sys
import pytest
from app.native_mcp.wire_contract import _decode, _shape, WireError

@pytest.mark.parametrize("raw", [b"a=1&a=2", b"a=%FF", b"a=%zz", b"a", b"x"*8193])
def test_invalid_form_rejected(raw):
    with pytest.raises(WireError):
        _decode(raw)

def test_exact_shape():
    assert _decode(b"client_id=test&state=a%2Bb")=={"client_id":"test","state":"a+b"}
    _shape({"client_id":"test","state":"a+b"},("client_id","state"))
    with pytest.raises(WireError):
        _shape({"client_id":"test","state":"a+b","extra":"1"},("client_id","state"))

def test_browser_http_import_does_not_load_optional_sdk():
    result=subprocess.run([sys.executable,"-c",
        "import sys; import app.native_mcp.browser_consent_http; "
        "assert not any(n == 'mcp' or n.startswith('mcp.') for n in sys.modules)"],
        capture_output=True,text=True,timeout=20)
    assert result.returncode==0, result.stderr
