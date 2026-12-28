"""Installer-only offline qualification in a dedicated hosted systemd scope.

A new, privately named nft table counts and drops non-loopback output
from sockets created inside the scope (including installer subprocesses).
Product daemons started by systemd live outside this scope; this is not
a claim about their network isolation.
"""
import copy
import json
import os
from pathlib import Path
import socket
import subprocess

from qualification_artifacts import VERSIONS, identity
from qualify_initial import fixture_snapshot, operator_call, require
from qualify_modes import plan_install, install_and_admit
from qualify_removal import assert_removed_runtime, cluster_binding

TABLE="drc_native_qualification_offline"
SCOPE="/system.slice/drc-native-qualification-offline.scope"
COUNTER="blocked"


def nft(*args, data=None):
    p=subprocess.run(["/usr/sbin/nft",*args],input=data,text=True,capture_output=True,timeout=20)
    require(p.returncode==0,"offline fixture nft operation failed")
    return p.stdout


def table_names(document):
    return {(row["table"]["family"],row["table"]["name"])
            for row in document["nftables"] if "table" in row}


def counter_evidence(document):
    rows=[row for row in document["nftables"] if "metainfo" not in row]
    require(len(rows)==4 and all(len(row)==1 for row in rows),"offline table inventory differs")
    by_kind={next(iter(row)):next(iter(row.values())) for row in rows}
    require(set(by_kind)=={"table","chain","counter","rule"},"offline table types differ")
    table,chain,counter,rule=(by_kind[k] for k in ("table","chain","counter","rule"))
    require(table["family"]=="inet" and table["name"]==TABLE and type(table["handle"]) is int,
            "offline table identity differs")
    for obj in (chain,counter,rule):
        require(obj["family"]=="inet" and obj["table"]==TABLE,"offline table resource differs")
    require(chain["name"]=="output" and chain["type"]=="filter" and chain["hook"]=="output"
            and chain["policy"]=="accept" and counter["name"]==COUNTER
            and rule["chain"]=="output" and rule["expr"][-1]=={"drop":None},
            "offline rule structure differs")
    require(type(counter["packets"]) is int and counter["packets"]>=0
            and type(counter["bytes"]) is int and counter["bytes"]>=0,"offline counters differ")
    static=copy.deepcopy(by_kind)
    static["counter"].pop("packets")
    static["counter"].pop("bytes")
    return static,counter["packets"]


class OfflineGuard:
    def __init__(self):
        self.binding=None

    def observe(self):
        return counter_evidence(json.loads(nft("-j","-a","list","table","inet",TABLE)))

    def checked_count(self):
        binding,packets=self.observe()
        require(binding==self.binding,"offline rule changed")
        return packets

    def __enter__(self):
        identity()
        require(os.geteuid()==0,"offline scope requires root")
        require(Path("/proc/self/cgroup").read_text().splitlines()==["0::"+SCOPE]
                and Path("/sys/fs/cgroup"+SCOPE).is_dir(),"not the dedicated offline systemd scope")
        require(("inet",TABLE) not in table_names(json.loads(nft("-j","list","tables"))),
                "offline table already exists")
        nft("-f","-",data=f"""add table inet {TABLE}
add counter inet {TABLE} {COUNTER}
add chain inet {TABLE} output {{ type filter hook output priority -10; policy accept; }}
add rule inet {TABLE} output socket cgroupv2 level 2 "{SCOPE.lstrip('/')}" oifname != "lo" counter name {COUNTER} drop
""")
        self.binding,packets=self.observe()
        require(packets==0,"offline rule started with packets")
        try:
            self.positive_control()
            require(self.checked_count()>0,"offline counter positive control did not match scope")
            nft("reset","counter","inet",TABLE,COUNTER)
            require(self.checked_count()==0,"offline counter did not reset")
        except BaseException:
            self.cleanup()
            raise
        return self

    @staticmethod
    def positive_control():
        # A single inert datagram to IETF TEST-NET-1. It is deliberately
        # before counter reset, not part of the measured installer run.
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
            try:
                s.sendto(b"native-offline-fixture",("192.0.2.1",9))
            except OSError:
                pass

    def cleanup(self):
        # Never flush the host ruleset or delete a substituted table.
        self.checked_count()
        nft("delete","table","inet",TABLE)
        require(("inet",TABLE) not in table_names(json.loads(nft("-j","list","tables"))),
                "owned offline table not removed")

    def __exit__(self,exc_type,exc,tb):
        try:
            self.packets=self.checked_count()
            require(self.packets==0,"installer attempted non-loopback egress")
        finally:
            self.cleanup()
        return False


def qualify_offline(operator,base,directory,record):
    before=fixture_snapshot()
    phases=[]
    with OfflineGuard() as guard:
        plan,sha=plan_install(operator,base,"dedicated")
        install_and_admit(operator,base,sha,"dedicated")
        original_db=cluster_binding(operator)
        require(fixture_snapshot()==before,"offline installation changed independent fixture")
        phases.append("install")
        candidate=str(directory/VERSIONS[1])
        prepared=operator_call(operator,base,"upgrade-stage","--candidate-bundle",candidate,
            "--confirm","UPGRADE",effect=True,expected="PREPARED")
        require(prepared["candidate"]["version"]==VERSIONS[1],"offline candidate differs")
        operator_call(operator,base,"upgrade","--candidate-bundle",candidate,
            "--confirm","UPGRADE","--writers-quiesced",effect=True)
        active=["--active-bundle",candidate]
        operator_call(operator,base,"status",*active,expected="ALREADY_INSTALLED")
        require(cluster_binding(operator)==original_db and fixture_snapshot()==before,
                "offline upgrade changed database identity or independent fixture")
        phases.append("upgrade")
        plan=operator_call(operator,base,"uninstall-plan",*active,expected="PLANNED")
        require(plan["active_version"]==VERSIONS[1] and plan["keep_database"],"offline removal scope differs")
        operator_call(operator,base,"uninstall",*active,"--confirm","UNINSTALL",
            "--expected-plan-sha256",plan["uninstall_plan_sha256"],effect=True,expected="UNINSTALLED")
        assert_removed_runtime()
        require(cluster_binding(operator)==original_db and fixture_snapshot()==before,
                "offline uninstall changed retained database or independent fixture")
        phases.append("uninstall")
    # Do not record offline PASS until the actual scope counter has been
    # read and the private test rule removed, even if all operations passed.
    require(phases==["install","upgrade","uninstall"] and guard.packets==0,
            "offline qualification incomplete")
    record("offline-install-upgrade-uninstall",phases=phases,blocked_packets=guard.packets,
           positive_control_verified=True,scope="installer-subprocesses-only")
