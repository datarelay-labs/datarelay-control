"""Evidence reducer and real service-accounting adapter contracts."""
import copy
import json
from pathlib import Path
import sys

import pytest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"e2e/native-install"))
import performance as p
import performance_resources as resources


def write_rows(path,rows):
    path.write_text("".join(json.dumps(x)+"\n" for x in rows))


def fixture(folder,mode,*,offset=0,duration=10,fanout=5):
    folder.mkdir()
    start=(100+offset)*p.NS
    throughput=start+duration*p.NS
    soak=throughput+p.NS
    end=soak+p.SOAK_NS
    meta={"schema_version":1,"mode":mode,"commit":"a"*40,"machine_sha256":"b"*64,
        "workload_sha256":"c"*64,"artifact_sha256":("d" if mode=="native" else "e")*64,
        "boot_id":"12345678-1234-1234-1234-123456789abc","run_id":mode,"fanout":fanout,
        "service_scope":"api+scheduler","clock":"monotonic_ns","cpu_unit":"ns","memory_unit":"bytes",
        "start_ns":start,"throughput_end_ns":throughput,"soak_start_ns":soak,"end_ns":end,
        "throughput_events":4,"soak_events":2}
    sources=[{"event_id":i,"offered_ns":start if i<=4 else soak+(i-5)*p.NS} for i in range(1,7)]
    receivers=[{"event_id":i,"route":k,"received_ns":t+min(p.NS*k, duration*p.NS)}
        for i,t in ((row["event_id"],row["offered_ns"]) for row in sources) for k in range(1,fanout+1)]
    times=sorted({start,throughput,soak,end,*range(start,end,10*p.NS)})
    samples=[{"t_ns":t,"services":{k:{"identity":mode+k,
              "cpu_ns":t-start+100,"peak_bytes":2000,"rss_bytes":1000} for k in p.SERVICES}} for t in times]
    data={"source.jsonl":sources,"receiver.jsonl":receivers,"resources.jsonl":samples,"failures.jsonl":[]}
    return meta,data


def publish(folder,meta,data):
    for name,rows in data.items(): write_rows(folder/name,rows)
    meta["files"]={name:p.digest(folder/name) for name in data}
    (folder/"manifest.json").write_text(json.dumps(meta))


@pytest.mark.parametrize("case",["pass","missing","duplicate","failure","slow","cpu","memory","rss"])
def test_performance_gate_calculates_real_thresholds(tmp_path,case):
    a,x=fixture(tmp_path/"a","native",duration=12 if case=="slow" else 10)
    b,y=fixture(tmp_path/"b","docker",offset=2000)
    if case=="missing": x["receiver.jsonl"].pop()
    if case=="duplicate": x["receiver.jsonl"].append(dict(x["receiver.jsonl"][0]))
    if case=="failure": x["failures.jsonl"].append({"kind":"delivery"})
    for row in x["resources.jsonl"]:
        for service in row["services"].values():
            if case=="cpu": service["cpu_ns"]*=2
            if case=="memory": service["peak_bytes"]*=2
            if case=="rss" and row["t_ns"]>a["soak_start_ns"]: service["rss_bytes"]=1101
    publish(tmp_path/"a",a,x);publish(tmp_path/"b",b,y)
    result=p.compare(tmp_path/"a",tmp_path/"b")
    assert result["status"]==("PASS" if case=="pass" else "FAIL")
    assert result["release_authorized"] is False and result["qualification_status"]=="NOT_RUN"
    assert set(result["native"]["latency_ms"])=={"p50","p95","p99"}
    if case=="pass": assert result["ratios"]=={"eps":1,"cpu":1,"memory":1}


@pytest.mark.parametrize("case",["commit","machine","workload","boot","overlap","short-soak","counter-reset","scope-drift","gap","foreign","source-gap","tamper","missing-boundary"])
def test_performance_refuses_incomparable_or_incomplete_evidence(tmp_path,case):
    a,x=fixture(tmp_path/"a","native")
    b,y=fixture(tmp_path/"b","docker",offset=0 if case=="overlap" else 2000)
    keys={"commit":"commit","machine":"machine_sha256","workload":"workload_sha256","boot":"boot_id"}
    if case in keys: b[keys[case]]="f"*len(b[keys[case]]) if case!="boot" else "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    if case=="short-soak": a["end_ns"]-=1
    if case=="counter-reset": x["resources.jsonl"][-1]["services"]["api"]["cpu_ns"]=0
    if case=="scope-drift": x["resources.jsonl"][-1]["services"]["api"]["identity"]="new"
    if case=="gap": del x["resources.jsonl"][-4:-1]
    if case=="foreign": x["receiver.jsonl"][0]["route"]=99
    if case=="source-gap": x["source.jsonl"].pop()
    if case=="missing-boundary": x["resources.jsonl"]=[row for row in x["resources.jsonl"] if row["t_ns"]!=a["soak_start_ns"]]
    publish(tmp_path/"a",a,x);publish(tmp_path/"b",b,y)
    if case=="tamper": (tmp_path/"a/receiver.jsonl").write_text("")
    with pytest.raises(ValueError): p.compare(tmp_path/"a",tmp_path/"b")


def test_percentile_nearest_rank():
    assert p.quantiles([i*1_000_000 for i in range(1,101)])=={"p50":50,"p95":95,"p99":99}


def test_native_sampler_checks_identity_and_real_counter_units(monkeypatch,tmp_path):
    state={"ActiveState":"active","InvocationID":"a"*32,"MainPID":"42",
           "ControlGroup":"/system.slice/datarelay-control-api.service","CPUUsageNSec":"1000","MemoryPeak":"2048"}
    monkeypatch.setattr(resources,"native_state",lambda _:dict(state))
    monkeypatch.setattr(resources,"cgroup",lambda _:tmp_path)
    monkeypatch.setattr(resources,"rss_bytes",lambda _:1024)
    assert resources.native_sample("api")=={"identity":"a"*32+":42","cpu_ns":1000,"peak_bytes":2048,"rss_bytes":1024}
    def changed(_):
        state["InvocationID"]="b"*32
        return 1024
    monkeypatch.setattr(resources,"rss_bytes",changed)
    with pytest.raises(ValueError,match="changed"): resources.native_sample("api")


def test_docker_sampler_converts_cpu_and_rejects_identity_change(monkeypatch,tmp_path):
    (tmp_path/"cpu.stat").write_text("usage_usec 123\nuser_usec 100\nsystem_usec 23\n")
    (tmp_path/"memory.peak").write_text("3000\n")
    state=["a"*64,"42","start","/scope"]
    monkeypatch.setattr(resources,"docker_state",lambda *a:tuple(state))
    monkeypatch.setattr(resources,"cgroup",lambda _:tmp_path)
    monkeypatch.setattr(resources,"rss_bytes",lambda _:1000)
    assert resources.docker_sample("api","b"*64)["cpu_ns"]==123000
    def changed(_):
        state[1]="43"
        return 1000
    monkeypatch.setattr(resources,"rss_bytes",changed)
    with pytest.raises(ValueError,match="changed"): resources.docker_sample("api","b"*64)
