"""Read-only service resource observations on a dedicated qualification VM."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import time

from performance import require, SERVICES, HEX

CGROUP=Path("/sys/fs/cgroup")
PROC=Path("/proc")
UNITS={k:f"datarelay-control-{k}.service" for k in SERVICES}
CONTAINERS={k:f"native-qualification-perf-{k}" for k in SERVICES}


def command(*args):
    return subprocess.check_output(args,text=True,timeout=20).strip()


def machine_identity():
    # Do not expose host identifiers, only bind both observations to the
    # same boot and hardware/kernel/cpu allocation.
    cpu=PROC/"cpuinfo"
    details={"machine":platform.machine(),"kernel":platform.release(),
        "cpu_models":sorted({line.split(":",1)[1].strip() for line in cpu.read_text().splitlines()
                            if line.startswith("model name")}),
        "cpus":sorted(os.sched_getaffinity(0)),
        "memory":next(line for line in (PROC/"meminfo").read_text().splitlines() if line.startswith("MemTotal:"))}
    return {"machine_sha256":hashlib.sha256(json.dumps(details,sort_keys=True).encode()).hexdigest(),
            "boot_id":(PROC/"sys/kernel/random/boot_id").read_text().strip()}


def cgroup(path):
    require(isinstance(path,str) and path.startswith("/") and path!="/"
            and ".." not in Path(path).parts,"invalid service cgroup")
    folder=CGROUP/path.lstrip("/")
    require(folder.is_dir() and folder.resolve()==folder,"invalid service cgroup path")
    return folder


def rss_bytes(folder):
    # Sum RSS of all processes in the service subtree. Shared pages are
    # counted per process identically for both deployments.
    pids=set()
    for listing in [folder/"cgroup.procs",*folder.rglob("cgroup.procs")]:
        pids.update(int(x) for x in listing.read_text().splitlines())
    require(bool(pids),"empty service cgroup")
    total=0
    for pid in sorted(pids):
        require(pid>1,"unexpected service process")
        # Races with an exiting child are evidence gaps, not a zero sample.
        membership=(PROC/str(pid)/"cgroup").read_text().strip()
        require(membership.startswith("0::"),"expected unified cgroup")
        group=cgroup(membership[3:])
        require(group==folder or group.is_relative_to(folder),"process escaped service cgroup")
        data=(PROC/str(pid)/"smaps_rollup").read_text()
        match=re.search(r"^Rss:\s+(\d+) kB$",data,re.MULTILINE)
        require(match is not None,"missing process RSS")
        total+=int(match.group(1))*1024
        require((PROC/str(pid)/"cgroup").read_text().strip()==membership,"process membership changed")
    require(total>0,"zero RSS")
    return total


def native_state(name):
    row=dict(x.split("=",1) for x in command("systemctl","show","--all",
        "--property=ActiveState,InvocationID,MainPID,ControlGroup,CPUUsageNSec,MemoryPeak",UNITS[name]).splitlines())
    require(row["ActiveState"]=="active" and int(row["MainPID"])>1
            and re.fullmatch(r"[0-9a-f]{32}",row["InvocationID"]),"native unit not active")
    require(row["ControlGroup"]=="/system.slice/"+UNITS[name],"native unit cgroup differs")
    return row


def native_sample(name):
    before=native_state(name)
    folder=cgroup(before["ControlGroup"])
    rss=rss_bytes(folder)
    after=native_state(name)
    keys=("InvocationID","MainPID","ControlGroup")
    require(all(before[k]==after[k] for k in keys),"native service changed during sample")
    cpu=int(after["CPUUsageNSec"])
    peak=int(after["MemoryPeak"])
    require(cpu>=0 and 0<peak<2**64-1,"native accounting not available")
    return {"identity":after["InvocationID"]+":"+after["MainPID"],
            "cpu_ns":cpu,"peak_bytes":peak,"rss_bytes":rss}


def docker_state(name,expected_image):
    # Request only selected fields; docker inspect's environment can
    # contain secrets and is never read or recorded.
    fields="{{.Id}}|{{.Image}}|{{.State.Pid}}|{{.State.Running}}|{{.State.StartedAt}}|{{.RestartCount}}"
    ident,image,pid,running,started,restarts=command("docker","inspect","--type","container",
        "--format",fields,CONTAINERS[name]).split("|")
    require(HEX.fullmatch(ident) and image=="sha256:"+expected_image
            and running=="true" and int(pid)>1 and int(restarts)==0,"Docker service identity differs")
    path=(PROC/pid/"cgroup").read_text().strip()
    require(path.startswith("0::"),"expected unified Docker cgroup")
    # The complete immutable container ID must own the final cgroup.
    require(Path(path[3:]).name in (ident,"docker-"+ident+".scope"),"Docker service cgroup differs")
    return ident,pid,started,path[3:]


def docker_sample(name,expected_image):
    before=docker_state(name,expected_image)
    folder=cgroup(before[3])
    rss=rss_bytes(folder)
    stats=dict(x.split() for x in (folder/"cpu.stat").read_text().splitlines())
    peak=int((folder/"memory.peak").read_text())
    require(docker_state(name,expected_image)==before,"Docker service changed during sample")
    require(int(stats["usage_usec"])>=0 and peak>0,"Docker accounting not available")
    return {"identity":before[0]+":"+before[1]+":"+before[2],
            "cpu_ns":int(stats["usage_usec"])*1000,"peak_bytes":peak,"rss_bytes":rss}


def sample(mode,expected_image=None):
    require(mode in ("native","docker"),"unknown measurement mode")
    if mode=="docker":
        require(isinstance(expected_image,str) and HEX.fullmatch(expected_image),"Docker image identity required")
    else:
        require(expected_image is None,"unexpected image")
    services={k:native_sample(k) if mode=="native" else docker_sample(k,expected_image) for k in SERVICES}
    return {"t_ns":time.monotonic_ns(),"services":services}
