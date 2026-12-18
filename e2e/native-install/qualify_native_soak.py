"""Native-only installed runtime qualification on a disposable hosted VM."""
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

import native_soak as s
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"native-runtime"))
import attach
import driver
from qualify_initial import run,require,root_binding

CGROUP=Path("/sys/fs/cgroup")
PROC=Path("/proc")


def unit_state(name):
    require(name in s.SERVICES,"unexpected service")
    unit=f"datarelay-control-{name}.service"
    props="ActiveState,InvocationID,MainPID,ControlGroup,CPUUsageNSec,MemoryPeak"
    row=dict(line.split("=",1) for line in run(["systemctl","show","--all","--property="+props,unit]).splitlines())
    require(row["ActiveState"]=="active" and int(row["MainPID"])>1 and
            re.fullmatch(r"[0-9a-f]{32}",row["InvocationID"]) and
            row["ControlGroup"]=="/system.slice/"+unit,"invalid native unit")
    return row


def rss(folder):
    require(folder.is_dir() and folder.resolve()==folder,"invalid native cgroup")
    pids=set()
    for path in [folder/"cgroup.procs",*folder.rglob("cgroup.procs")]:
        pids.update(int(x) for x in path.read_text().splitlines())
    require(bool(pids),"empty native cgroup")
    total=0
    for pid in pids:
        require(pid>1,"unexpected native PID")
        root=PROC/str(pid)
        membership=(root/"cgroup").read_text().strip()
        require(membership.startswith("0::/"),"unified cgroup required")
        group=CGROUP/membership[4:]
        require(group==folder or group.is_relative_to(folder),"process escaped unit")
        match=re.search(r"^Rss:\s+(\d+) kB$",(root/"smaps_rollup").read_text(),re.M)
        require(match is not None and (root/"cgroup").read_text().strip()==membership,"RSS observation changed")
        total+=int(match.group(1))*1024
    require(total>0,"missing RSS")
    return total


def sample_service(name):
    before=unit_state(name)
    memory=rss(CGROUP/before["ControlGroup"].lstrip("/"))
    after=unit_state(name)
    require(all(before[k]==after[k] for k in ("InvocationID","MainPID","ControlGroup")),"service identity changed")
    cpu=int(after["CPUUsageNSec"])
    peak=int(after["MemoryPeak"])
    require(cpu>=0 and 0<peak<2**64-1,"unit accounting not available")
    return {"identity":after["InvocationID"]+":"+after["MainPID"],"cpu_ns":cpu,
            "peak_bytes":peak,"rss_bytes":memory}


def sample():
    result={name:sample_service(name) for name in s.SERVICES}
    return {"t_ns":time.monotonic_ns(),"services":result}


def configure(api,port):
    base=f"http://127.0.0.1:{port}"
    con=api.call("POST","/api/v1/connectors/",{"name":"native-soak-source",
        "auth_type":"bearer","base_url":base,"bearer_token":s.TOKEN})
    stream=api.call("POST","/api/v1/streams/",{"name":"native-soak-stream",
        "connector_id":int(con["id"]),"source_id":int(con["source_id"]),
        "stream_type":"HTTP_API_POLLING","config_json":s.SOURCE_CONFIG,
        "polling_interval":3,"enabled":False,"status":"STOPPED",
        "rate_limit_json":{"max_requests":1000,"per_seconds":60}})
    sid=int(stream["id"])
    api.call("POST",f"/api/v1/runtime/mappings/stream/{sid}/save",s.MAPPING)
    ids=[]
    for route in range(1,s.ROUTES+1):
        dest=api.call("POST","/api/v1/destinations/",{"name":f"native-soak-dest-{route}",
            "destination_type":"WEBHOOK_POST","config_json":{"url":base+f"/hook/{route}",
            "retry_count":0,"retry_backoff_seconds":0.1},"rate_limit_json":{"max_events":10000,"per_seconds":1}})
        item=api.call("POST","/api/v1/routes/",{"stream_id":sid,"destination_id":int(dest["id"]),
            "name":f"native-soak-route-{route}","enabled":True,"failure_policy":"LOG_AND_CONTINUE",
            "rate_limit_json":{"max_events":10000,"per_seconds":1}})
        ids.append(int(item["id"]))
    require(len(set(ids))==s.ROUTES,"route identity differs")
    return sid,ids


def checkpoint(connect,sid):
    conn=connect()
    try:
        conn.set_session(readonly=True)
        with conn.cursor() as q:
            q.execute("SELECT checkpoint_value_json FROM checkpoints WHERE stream_id=%s",(sid,))
            row=q.fetchone()
            last=(row[0] or {}).get("last_success_event") if row else None
            return last.get("seq") if isinstance(last,dict) else None
    finally:
        conn.close()


def db_verify(connect,sid,routes):
    require(checkpoint(connect,sid)==s.TOTAL,"final checkpoint differs")
    conn=connect()
    try:
        conn.set_session(readonly=True)
        with conn.cursor() as q:
            q.execute("SELECT stage,route_id,count(*) FROM delivery_logs WHERE stream_id=%s GROUP BY stage,route_id",(sid,))
            rows=q.fetchall()
            require(set(routes)<={rid for stage,rid,n in rows if stage=="route_send_success"} and
                    any(stage=="run_complete" for stage,rid,n in rows),"missing delivery log evidence")
            require(not any("fail" in stage or "error" in stage for stage,rid,n in rows),"failed delivery stage")
    finally:
        conn.close()


def measure(api,connect,folder,*,sampler=sample):
    fixture=s.Fixture(folder)
    def observe():
        row=sampler()
        fixture.append("resources",row)
        return row["t_ns"]
    with s.serve(fixture) as port:
        sid,routes=configure(api,port)
        start=observe()
        fixture.start(start)
        try:
            api.call("POST",f"/api/v1/streams/{sid}/start")
            while not fixture.complete(s.BURST):
                require(time.monotonic_ns()-start<600*s.NS,"burst deadline")
                time.sleep(2)
                observe()
            burst_end=observe()
            soak=observe()
            fixture.soak(soak)
            while (time.monotonic_ns()-soak<s.DURATION*s.NS or not fixture.complete(s.TOTAL)
                   or checkpoint(connect,sid)!=s.TOTAL):
                require(time.monotonic_ns()-soak<s.DURATION*s.NS+s.DRAIN,"soak deadline")
                time.sleep(2)
                observe()
            end=observe()
        finally:
            api.token=None
            api.token=api.call("POST","/api/v1/auth/login",{"username":"admin",
                      "password":os.environ["NRE_ADMIN_NEW_PASSWORD"]})["access_token"]
            api.call("POST",f"/api/v1/streams/{sid}/stop")
        db_verify(connect,sid,routes)
    result=s.reduce(folder,start,burst_end,soak,end)
    result["observations_sha256"]={}
    for path in sorted(folder.glob("*.jsonl")):
        with path.open("rb") as f:
            result["observations_sha256"][path.name]=hashlib.file_digest(f,"sha256").hexdigest()
    return result


def qualify(folder):
    ctx,env,py,process,binding=attach.admit(attach.URL,attach.CONFIG)
    os.environ.update(env)
    import psycopg2
    api=driver.Api(attach.URL,ca=str(attach.CA))
    driver.login(api)
    result=measure(api,lambda:psycopg2.connect(env["DATABASE_URL"],connect_timeout=5),folder)
    require(attach.installed_processes()==process and root_binding()==binding,
            "measurement changed lifecycle identity")
    (folder/"result.json").write_text(json.dumps({**ctx,**result,"scope":"installed-native-soak",
        "status":"PASS","checkpoint_verified":True,"same_services":True},sort_keys=True)+"\n")


if __name__=="__main__":
    import argparse
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--evidence",required=True,type=Path)
    qualify(p.parse_args().evidence)
