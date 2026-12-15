"""Pure restricted network admission contracts; no network or DB effects."""
from copy import deepcopy
import pytest
from app.config import settings
from app.runtime.scheduled_network import (
    configured_profile, require_current_profile, ScheduledNetworkRejected,
)


@pytest.fixture
def policy(monkeypatch):
    raw={"7":{"connector_id":3,"source_id":4,
        "source":{"url":"http://127.0.0.1:18091/events","address":"127.0.0.1"},
        "routes":[{"route_id":8,"destination_id":9,"port":15514}]}}
    monkeypatch.setattr(settings,"APP_ENV","test")
    monkeypatch.setattr(settings,"GDC_MCP_SCHEDULED_NETWORK",raw)
    return raw


def test_exact_static_profile_and_drift(policy,monkeypatch):
    p=configured_profile(7)
    cfg={"base_url":"http://127.0.0.1:18091","auth_type":"no_auth",
         "common_headers":{"Accept":"application/json, text/plain, */*","Content-Type":"application/json"}}
    stream={"method":"GET","endpoint":"/events","pagination":{"type":"none"}}
    p.require_source(cfg,stream,None)
    p.require_source(cfg,stream,{"last_success_event":{"id":1}})
    dest={"host":"127.0.0.1","port":15514,"timeout_seconds":1}
    runtime={"id":7,"connector_id":3,"source_id":4,"source_type":"HTTP_API_POLLING",
        "routes":[{"id":8,"destination":{"id":9,"enabled":True,"destination_type":"SYSLOG_UDP","config":dest}}]}
    p.require_context(runtime)
    for changed in (dict(cfg,common_headers={"Authorization":"not-allowed"}),
                    dict(cfg,base_url="http://127.0.0.1:18092"),
                    dict(cfg,http_proxy="http://127.0.0.1:18092"),
                    dict(cfg,auth_type="basic")):
        with pytest.raises(ScheduledNetworkRejected):
            p.require_source(changed,stream,None)
    with pytest.raises(ScheduledNetworkRejected):
        p.require_source(cfg,dict(stream,incremental_fetch={"strategy":"cursor"}),None)
    for changed in (dict(dest,port=15515),dict(dest,host="localhost"),dict(dest,timeout_seconds=3)):
        with pytest.raises(ScheduledNetworkRejected):
            p.require_destination(8,"SYSLOG_UDP",changed)
    with pytest.raises(ScheduledNetworkRejected):
        p.require_destination(0,"SYSLOG_UDP",dest)
    changed=deepcopy(runtime)
    changed["routes"][0]["destination"]["id"]=99
    with pytest.raises(ScheduledNetworkRejected):
        p.require_context(changed)
    policy["7"]["routes"][0]["port"]=15515
    with pytest.raises(ScheduledNetworkRejected):
        require_current_profile(7,p.fingerprint)
    monkeypatch.setattr(settings,"GDC_MCP_SCHEDULED_NETWORK",{})
    with pytest.raises(ScheduledNetworkRejected):
        require_current_profile(7,p.fingerprint)


def test_no_production_or_implicit_target(policy,monkeypatch):
    assert configured_profile(999) is None
    monkeypatch.setattr(settings,"APP_ENV","production")
    with pytest.raises(ScheduledNetworkRejected):
        configured_profile(7)
    monkeypatch.setattr(settings,"APP_ENV","test")
    policy["7"]["source"]["url"]="https://example.invalid/events"
    policy["7"]["source"]["address"]="192.0.2.1"
    with pytest.raises(ScheduledNetworkRejected):
        configured_profile(7)
