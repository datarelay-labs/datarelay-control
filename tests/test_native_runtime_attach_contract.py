"""Installed runtime attach boundary contracts; no real product connection."""
from pathlib import Path
import sys
import pytest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"e2e/native-runtime"))
import attach
import driver


@pytest.mark.parametrize("url,path",[
    ("http://localhost:18443",attach.CONFIG),
    ("https://127.0.0.1:18443",attach.CONFIG),
    ("https://localhost:18443/extra",attach.CONFIG),
    ("https://localhost:18443",Path("/tmp/env")),
    ("https://remote.example:18443",attach.CONFIG)])
def test_attach_refuses_noncanonical_endpoint(url,path):
    with pytest.raises(RuntimeError): attach.endpoint(url,path)


def test_attach_exact_endpoint():
    attach.endpoint(attach.URL,attach.CONFIG)


@pytest.mark.parametrize("field,value",[
    ("DATABASE_URL","postgresql://role:fixture@remote.example:55433/datarelay_control"),
    ("DATABASE_URL","postgresql://datarelay_control:fixture@127.0.0.1:5432/datarelay_control"),
    ("DATABASE_URL","postgresql://datarelay_control:fixture@127.0.0.1:55433/customer"),
    ("GDC_DEPLOYMENT_MODE","docker"),("APP_ENV","development"),("REQUIRE_AUTH","false"),
    ("GDC_PROTECTION_HASH_SALT","")])
def test_attach_refuses_wrong_runtime_identity(field,value):
    values={"DATABASE_URL":"postgresql://datarelay_control:fixture@127.0.0.1:55433/datarelay_control",
        "GDC_DEPLOYMENT_MODE":"native","APP_ENV":"production","REQUIRE_AUTH":"true","GDC_PROTECTION_HASH_SALT":"fixture"}
    values[field]=value
    with pytest.raises(RuntimeError): attach.validate_values(values)


def test_attach_env_does_not_propagate_other_configuration():
    values={"DATABASE_URL":"postgresql://datarelay_control:fixture@127.0.0.1:55433/datarelay_control",
        "GDC_DEPLOYMENT_MODE":"native","APP_ENV":"production","REQUIRE_AUTH":"true","GDC_PROTECTION_HASH_SALT":"fixture",
        "PYTHONPATH":"foreign","LD_PRELOAD":"foreign","HTTPS_PROXY":"foreign","GDC_SEED_ADMIN_PASSWORD":"seed-fixture"}
    env=attach.validate_values(values)
    assert set(env)=={"DATABASE_URL","GDC_PROTECTION_HASH_SALT","GDC_SEED_ADMIN_PASSWORD","NRE_ADMIN_NEW_PASSWORD"}
    assert env["GDC_SEED_ADMIN_PASSWORD"]=="seed-fixture" and env["NRE_ADMIN_NEW_PASSWORD"]!="seed-fixture"


def test_driver_tls_uses_explicit_ca_no_proxy_no_redirect(monkeypatch):
    context=object()
    monkeypatch.setattr(driver.ssl,"create_default_context",lambda **kw:context)
    args=[]
    monkeypatch.setattr(driver.urllib.request,"HTTPSHandler",lambda **kw:("https",kw))
    monkeypatch.setattr(driver.urllib.request,"build_opener",lambda *a:args.extend(a) or object())
    api=driver.Api(attach.URL,ca="fixture-ca")
    assert api.opener is not None and args[0].proxies=={} and args[1]==("https",{"context":context})
    assert args[2].redirect_request(None,None,302,None,None,"https://foreign.example") is None
    with pytest.raises(ValueError): driver.Api("http://localhost",ca="fixture-ca")


def test_attach_dispatch_precedes_standalone_start():
    script=(ROOT/"e2e/native-runtime/run-native-runtime-e2e.sh").read_text()
    assert script.index('exec /usr/bin/python3.12 -B "$HERE/attach.py"')<script.index('"$PG_BIN/initdb" -D')
    source=(ROOT/"e2e/native-runtime/attach.py").read_text()
    assert "committed_install_record" in source and "sealed_tree_digest" in source
    assert "set_session(readonly=True)" in source
    assert "installed_processes()==process and root_binding()==binding" in source
    assert "pg_ctl" not in source and "alembic upgrade" not in source
