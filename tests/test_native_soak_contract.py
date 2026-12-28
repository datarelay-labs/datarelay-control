"""Native-only synthetic fixture and evidence contracts.

These tests do not connect to an installed product or measure its speed.
"""
import json
from pathlib import Path
import sys
import urllib.request

import pytest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"e2e/native-install"))
import native_soak as s


@pytest.fixture
def small(monkeypatch):
    # Keep the 30-minute time boundaries, using a smaller synthetic
    # evidence set and virtual timestamps rather than a wall-clock soak.
    monkeypatch.setattr(s,"BURST",3)
    monkeypatch.setattr(s,"RATE",1)
    monkeypatch.setattr(s,"TOTAL",1803)
    monkeypatch.setattr(s,"ROUTES",2)
    monkeypatch.setattr(s,"PAGE",3)


def evidence(folder):
    start=100*s.NS
    burst_end=start+10*s.NS
    soak=burst_end+s.NS
    end=soak+s.DURATION*s.NS+5*s.NS
    source=[{"seq":i,"t_ns":start+s.NS if i<=s.BURST else soak+(i-s.BURST)*s.NS}
            for i in range(1,s.TOTAL+1)]
    receiver=[{"seq":row["seq"],"route":route,"t_ns":row["t_ns"]+route*s.NS}
              for row in source for route in range(1,s.ROUTES+1)]
    times=sorted({start,burst_end,soak,end,*range(start,end,10*s.NS)})
    resources=[{"t_ns":t,"services":{name:{"identity":name+"-fixture",
                "cpu_ns":1000+(t-start)//10,"peak_bytes":2000,"rss_bytes":1000}
               for name in s.SERVICES}} for t in times]
    return (start,burst_end,soak,end),{"source":source,"receiver":receiver,"resources":resources,"failures":[]}


def publish(folder,records):
    folder.mkdir()
    for name,rows in records.items():
        (folder/(name+".jsonl")).write_text("".join(json.dumps(row)+"\n" for row in rows))


@pytest.mark.parametrize("case",["pass","lost","duplicate","foreign-route","failure","source-gap",
    "late-offer","early-offer","short-soak","sample-gap","restart","counter-reset","peak-reset",
    "rss-growth","missing-phase"])
def test_native_soak_evidence_is_complete_and_continuous(tmp_path,small,case):
    bounds,data=evidence(tmp_path)
    if case=="lost": data["receiver"].pop()
    if case=="duplicate": data["receiver"].append(dict(data["receiver"][0]))
    if case=="foreign-route": data["receiver"][0]["route"]=99
    if case=="failure": data["failures"].append({"kind":"fixture"})
    if case=="source-gap": data["source"].pop()
    if case=="late-offer": data["source"][10]["t_ns"]+=16*s.NS
    if case=="early-offer": data["source"][10]["t_ns"]-=s.NS
    if case=="short-soak": bounds=(*bounds[:3],bounds[2]+s.DURATION*s.NS-1)
    if case=="sample-gap": del data["resources"][-4:-1]
    if case=="restart": data["resources"][-1]["services"]["api"]["identity"]="new"
    if case=="counter-reset": data["resources"][-1]["services"]["api"]["cpu_ns"]=0
    if case=="peak-reset": data["resources"][-1]["services"]["api"]["peak_bytes"]=1
    if case=="rss-growth": data["resources"][-1]["services"]["api"]["rss_bytes"]=1201
    if case=="missing-phase":
        data["resources"]=[row for row in data["resources"] if row["t_ns"]!=bounds[2]]
    publish(tmp_path/"evidence",data)
    if case!="pass":
        with pytest.raises(ValueError): s.reduce(tmp_path/"evidence",*bounds)
        return
    report=s.reduce(tmp_path/"evidence",*bounds)
    assert report["source_events"]==1803 and report["deliveries"]==3606
    assert report["missing"]==report["duplicates"]==report["failures"]==0
    assert report["burst_eps"]==.3 and report["soak_offered_eps"]==1
    assert report["rss_growth_fraction"]==0 and report["soak_seconds"]==1805
    assert report["latency_ms"]=={"p50":1000,"p95":2000,"p99":2000}


def test_real_loopback_fixture_with_private_synthetic_data(tmp_path,small):
    clock=[100*s.NS]
    fixture=s.Fixture(tmp_path/"fixture",clock=lambda:clock[0])
    with s.serve(fixture) as port:
        origin=f"http://127.0.0.1:{port}"
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        def get(after=0):
            req=urllib.request.Request(origin+f"/api/events?after_seq={after}",
                headers={"Authorization":"Bearer "+s.TOKEN})
            with opener.open(req,timeout=3) as response:
                return json.load(response)["data"]["items"]
        def post(route,value):
            req=urllib.request.Request(origin+f"/hook/{route}",data=json.dumps(value).encode(),
                headers={"Content-Type":"application/json"})
            with opener.open(req,timeout=3) as response:
                assert json.load(response)=={"ok":True}
        assert get()==[]
        fixture.start(clock[0])
        offered=get()
        assert len(offered)==3 and get()==offered
        with pytest.raises(ValueError): fixture.soak(clock[0]+1)
        with pytest.raises(ValueError): fixture.receive(1,{"seq":1})
        for value in offered:
            for route in (1,2): post(route,value)
        post(1,offered[0])
        assert fixture.complete(3)
        clock[0]+=s.NS
        fixture.soak(clock[0])
        assert get(3)==[]
        clock[0]+=s.NS
        assert get(3)==[s.event(4)]
        assert len(s.rows(fixture.folder,"source"))==4
        assert len(s.rows(fixture.folder,"receiver"))==7
        with pytest.raises(ValueError): fixture.source(1000)

@pytest.mark.parametrize("case",["valid","restarted","unavailable"])
def test_native_sampler_refuses_changed_identity_or_unavailable_accounting(monkeypatch,tmp_path,case):
    import qualify_native_soak as q
    state={"InvocationID":"a"*32,"MainPID":"42","ControlGroup":"/system.slice/datarelay-control-api.service",
           "CPUUsageNSec":"1000","MemoryPeak":str(2**64-1 if case=="unavailable" else 2048)}
    monkeypatch.setattr(q,"unit_state",lambda _:dict(state))
    def memory(_):
        if case=="restarted": state["MainPID"]="43"
        return 1024
    monkeypatch.setattr(q,"rss",memory)
    if case=="valid":
        assert q.sample_service("api")=={"identity":"a"*32+":42","cpu_ns":1000,"peak_bytes":2048,"rss_bytes":1024}
    else:
        with pytest.raises(RuntimeError): q.sample_service("api")
