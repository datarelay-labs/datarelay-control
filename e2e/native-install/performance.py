"""Native/Docker C-PERF evidence reduction, no product effects.

Inputs are raw, run-scoped observations, not caller-supplied averages or
a release attestation. Both runs must be sequential on the same disposable
machine and exact commit/workload. See performance.md for collection.
"""
from __future__ import annotations
import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import re

SCHEMA=1
NS=1_000_000_000
SERVICES=("api","scheduler")
HEX=re.compile(r"[0-9a-f]{64}")
SHA=re.compile(r"[0-9a-f]{40}")
REQUIRED_FANOUT=(1,2,5)
SOAK_NS=1800*NS
MAX_GAP_NS=15*NS


def require(ok,message):
    if not ok:
        raise ValueError(message)


def read_json(path):
    require(path.is_file() and not path.is_symlink(),"missing or linked evidence")
    return json.loads(path.read_text())


def rows(path):
    require(path.is_file() and not path.is_symlink(),"missing or linked observations")
    with path.open() as f:
        for line in f:
            require(bool(line.strip()),"blank observation")
            yield json.loads(line)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()


def positive_int(value):
    return type(value) is int and value>0


def nonnegative_int(value):
    return type(value) is int and value>=0


def quantiles(values):
    require(bool(values),"no latency observations")
    ordered=sorted(values)
    return {f"p{p}":ordered[max(0,math.ceil(len(ordered)*p/100)-1)]/1_000_000
            for p in (50,95,99)}


def verify_manifest(folder,mode):
    m=read_json(folder/"manifest.json")
    require(m["schema_version"]==SCHEMA and m["mode"]==mode,"wrong measurement mode")
    require(SHA.fullmatch(m["commit"]) and HEX.fullmatch(m["machine_sha256"])
            and HEX.fullmatch(m["workload_sha256"]) and HEX.fullmatch(m["artifact_sha256"]),
            "invalid measurement identity")
    require(isinstance(m["boot_id"],str) and re.fullmatch(r"[0-9a-f-]{36}",m["boot_id"]),
            "invalid boot identity")
    require(isinstance(m["run_id"],str) and m["run_id"] and m["fanout"] in REQUIRED_FANOUT
            and type(m["fanout"]) is int,"invalid run or fanout")
    require(m["service_scope"]=="api+scheduler" and m["clock"]=="monotonic_ns",
            "measurement scope differs")
    require(m["cpu_unit"]=="ns" and m["memory_unit"]=="bytes","measurement unit differs")
    require(set(m["files"])=={"source.jsonl","receiver.jsonl","resources.jsonl","failures.jsonl"},
            "measurement file inventory differs")
    for name,sha in m["files"].items():
        require(HEX.fullmatch(sha) and digest(folder/name)==sha,"observation hash differs")
    for field in ("start_ns","throughput_end_ns","soak_start_ns","end_ns","throughput_events","soak_events"):
        require(positive_int(m[field]),"invalid measurement boundary")
    require(m["start_ns"]<m["throughput_end_ns"]<=m["soak_start_ns"]<m["end_ns"]
            and m["end_ns"]-m["soak_start_ns"]>=SOAK_NS,"incomplete throughput or 30m soak")
    return m


def delivery_metrics(folder,m):
    routes=set(range(1,m["fanout"]+1))
    n=m["throughput_events"]+m["soak_events"]
    require(n<=10_000_000,"measurement too large")
    offered={}
    for row in rows(folder/"source.jsonl"):
        seq,t=row["event_id"],row["offered_ns"]
        require(positive_int(seq) and seq<=n and positive_int(t) and m["start_ns"]<=t<=m["end_ns"],
                "source observation outside workload")
        require(seq not in offered,"duplicate source offer")
        require((t<=m["throughput_end_ns"] if seq<=m["throughput_events"]
                 else t>=m["soak_start_ns"]),"source phase differs")
        offered[seq]=t
    require(len(offered)==n,"source workload incomplete")
    receipts={}
    duplicate=0
    for row in rows(folder/"receiver.jsonl"):
        seq,route,t=row["event_id"],row["route"],row["received_ns"]
        require(type(seq) is int and seq in offered and type(route) is int and route in routes
                and positive_int(t) and offered[seq]<=t<=m["end_ns"],"foreign or invalid receiver receipt")
        key=(seq,route)
        if key in receipts:
            duplicate+=1
        else:
            receipts[key]=t
    expected=n*len(routes)
    missing=expected-len(receipts)
    failure_count=sum(1 for _ in rows(folder/"failures.jsonl"))
    # Partial results remain useful diagnostics; never count them PASS.
    throughput=[t-offered[seq] for (seq,route),t in receipts.items() if seq<=m["throughput_events"]]
    throughput_last=max((t for (seq,route),t in receipts.items() if seq<=m["throughput_events"]),default=0)
    require(throughput_last<=m["throughput_end_ns"],"throughput boundary omits late receipt")
    completed=sum(all((seq,route) in receipts for route in routes) for seq in range(1,m["throughput_events"]+1))
    eps=completed*NS/(m["throughput_end_ns"]-m["start_ns"])
    return {"input_events":n,"completed_throughput_events":completed,
            "expected_deliveries":expected,"received_deliveries":len(receipts),"missing":missing,
            "duplicates":duplicate,"failures":failure_count,"eps":eps,
            "latency_ms":quantiles(throughput) if throughput else None}


def resource_metrics(folder,m):
    samples=list(rows(folder/"resources.jsonl"))
    require(len(samples)>=3 and samples[0]["t_ns"]==m["start_ns"]
            and samples[-1]["t_ns"]==m["end_ns"],"resource sample boundaries differ")
    identity=None
    prev=None
    for sample in samples:
        require(set(sample["services"])==set(SERVICES),"resource service scope differs")
        t=sample["t_ns"]
        require(positive_int(t) and (prev is None or 0<t-prev["t_ns"]<=MAX_GAP_NS),
                "resource sample gap or clock regression")
        ids={}
        for name in SERVICES:
            x=sample["services"][name]
            require(isinstance(x["identity"],str) and bool(x["identity"]),"missing service identity")
            ids[name]=x["identity"]
            require(all(nonnegative_int(x[k]) for k in ("cpu_ns","peak_bytes","rss_bytes"))
                    and x["peak_bytes"]>0 and x["rss_bytes"]>0,"invalid resource observation")
            if prev:
                old=prev["services"][name]
                require(x["cpu_ns"]>=old["cpu_ns"] and x["peak_bytes"]>=old["peak_bytes"],
                        "counter reset or service restart")
        require(len(set(ids.values()))==2,"duplicate resource scope")
        if identity is None: identity=ids
        require(ids==identity,"service identity changed")
        prev=sample
    end=m["throughput_end_ns"]
    measured=next((x for x in samples if x["t_ns"]==end),None)
    require(measured is not None,"missing throughput boundary sample")
    first=samples[0]["services"]
    cpu=sum(measured["services"][k]["cpu_ns"]-first[k]["cpu_ns"] for k in SERVICES)
    require(cpu>0,"no measured CPU")
    # Sum the two service lifetime high-water marks (conservative peak),
    # identical scope on both deployments; fresh processes required.
    peak=sum(samples[-1]["services"][k]["peak_bytes"] for k in SERVICES)
    soak=next((x for x in samples if x["t_ns"]==m["soak_start_ns"]),None)
    require(soak is not None,"missing soak baseline sample")
    rss=lambda sample:sum(sample["services"][k]["rss_bytes"] for k in SERVICES)
    base=rss(soak)
    # Maximum observed growth, not only final RSS (which can hide a spike).
    growth=max(0,max(rss(x) for x in samples if x["t_ns"]>=m["soak_start_ns"])-base)/base
    return {"cpu_ns_per_event":cpu/m["throughput_events"],"peak_bytes":peak,
            "rss_growth_fraction":growth,"soak_seconds":(m["end_ns"]-m["soak_start_ns"])/NS}


def reduce(folder,mode):
    m=verify_manifest(folder,mode)
    return m,{**delivery_metrics(folder,m),**resource_metrics(folder,m)}


def compare(native,docker):
    a,x=reduce(native,"native")
    b,y=reduce(docker,"docker")
    for field in ("commit","machine_sha256","boot_id","workload_sha256","fanout","throughput_events","soak_events"):
        require(a[field]==b[field],"unmatched "+field)
    require(a["run_id"]!=b["run_id"] and
            (a["end_ns"]<b["start_ns"] or b["end_ns"]<a["start_ns"]),"overlapping or reused measurements")
    require(y["eps"]>0 and y["cpu_ns_per_event"]>0 and y["peak_bytes"]>0,"invalid Docker baseline")
    checks={
        "zero_failures":x["failures"]==y["failures"]==0,
        "exactly_once":all(v["missing"]==v["duplicates"]==0 for v in (x,y)),
        "eps_at_least_90_percent":x["eps"]>=.9*y["eps"],
        "cpu_at_most_110_percent":x["cpu_ns_per_event"]<=1.1*y["cpu_ns_per_event"],
        "memory_at_most_110_percent":x["peak_bytes"]<=1.1*y["peak_bytes"],
        "rss_growth_at_most_10_percent":x["rss_growth_fraction"]<=.10,
    }
    return {"schema_version":SCHEMA,"scope":"C-PERF-native-docker-observation-comparison",
            "commit":a["commit"],"fanout":a["fanout"],"native":x,"docker":y,
            "ratios":{"eps":x["eps"]/y["eps"],"cpu":x["cpu_ns_per_event"]/y["cpu_ns_per_event"],
                      "memory":x["peak_bytes"]/y["peak_bytes"]},
            "checks":checks,"status":"PASS" if all(checks.values()) else "FAIL",
            # A numeric comparison is not a complete live workload or
            # release qualification. Capture orchestration and continuous
            # source-load evidence are separate required gates.
            "qualification_status":"NOT_RUN","release_authorized":False}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--native",type=Path,required=True)
    p.add_argument("--docker",type=Path,required=True)
    args=p.parse_args()
    try:
        result=compare(args.native,args.docker)
    except (ValueError,KeyError,TypeError,OSError) as e:
        p.exit(2,"Performance evidence not admitted: "+str(e)+"\n")
    print(json.dumps(result,sort_keys=True,indent=2))
    return 0 if result["status"]=="PASS" else 1


if __name__=="__main__":
    raise SystemExit(main())
