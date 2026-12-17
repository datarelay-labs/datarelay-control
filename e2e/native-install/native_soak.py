"""Native-only synthetic runtime qualification. No alternate deployment.

The source and receivers are bound to loopback in an admitted disposable
host. Record actual source offers, receiver identities and service
accounting, rather than extrapolating a short functional test.
"""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlsplit, parse_qs

NS=1_000_000_000
BURST=3000
RATE=10
DURATION=1800
TOTAL=BURST+RATE*DURATION
ROUTES=5
PAGE=100
MAX_GAP=15*NS
DRAIN=120*NS
TOKEN="native-soak-fixture"
FIELDS=("seq","event_id","message","nested")
SERVICES=("api","scheduler")
SOURCE_CONFIG={"endpoint":"/api/events","method":"GET","params":{"after_seq":"{{checkpoint.cursor}}"},
               "pagination":{"type":"none"},"event_array_path":"$.data.items",
               "checkpoint":{"cursor_path":"$.data.items[*].seq"}}
MAPPING={"event_array_path":"$.data.items","field_mappings":{k:"$."+k for k in FIELDS}}


def require(ok,message):
    if not ok:
        raise ValueError(message)


def event(seq):
    return {"seq":seq,"event_id":f"native-soak-{seq}","message":"Synthetic event "+str(seq),
            "nested":{"sequence":seq,"items":[1,2,3],"enabled":True}}


class Fixture:
    def __init__(self,folder,clock=time.monotonic_ns):
        self.folder=folder
        self.clock=clock
        self.lock=threading.Lock()
        self.start_ns=None
        self.soak_ns=None
        self.offered={}
        self.received=set()
        folder.mkdir(mode=0o700,exist_ok=False)
        for name in ("source","receiver","failures","resources"):
            (folder/(name+".jsonl")).touch(exist_ok=False)

    def append(self,name,row):
        with (self.folder/(name+".jsonl")).open("a") as f:
            f.write(json.dumps(row,sort_keys=True)+"\n")

    def fail(self,kind):
        with self.lock:
            self.append("failures",{"kind":kind,"t_ns":self.clock()})

    def start(self,t):
        with self.lock:
            require(self.start_ns is None and t<=self.clock(),"invalid start")
            self.start_ns=t

    def soak(self,t):
        with self.lock:
            require(self.start_ns is not None and self.soak_ns is None and
                    len(self.received)==BURST*ROUTES and self.start_ns<t<=self.clock(),"burst not complete")
            self.soak_ns=t

    def source(self,after):
        require(type(after) is int and 0<=after<=TOTAL,"invalid cursor")
        with self.lock:
            now=self.clock()
            require(after==0 or after in self.offered,"unknown cursor")
            available=0 if self.start_ns is None else BURST
            if self.soak_ns is not None:
                available+=min(RATE*DURATION,max(0,(now-self.soak_ns)*RATE//NS))
            result=[]
            for seq in range(after+1,min(after+PAGE,available)+1):
                if seq not in self.offered:
                    self.offered[seq]=now
                    self.append("source",{"seq":seq,"t_ns":now})
                result.append(event(seq))
            return {"data":{"items":result}}

    def receive(self,route,body):
        require(type(route) is int and 1<=route<=ROUTES and isinstance(body,dict),"invalid receipt")
        seq=body.get("seq")
        require(type(seq) is int and 1<=seq<=TOTAL,"invalid event")
        expected=event(seq)
        require(all(k in body and body[k]==expected[k] for k in FIELDS),"payload mismatch")
        with self.lock:
            require(seq in self.offered,"unknown offer")
            self.append("receiver",{"seq":seq,"route":route,"t_ns":self.clock()})
            self.received.add((seq,route))

    def complete(self,count):
        with self.lock:
            return sum(seq<=count for seq,route in self.received)==count*ROUTES

    def handler(self):
        fixture=self
        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                self.request.settimeout(10)
                super().setup()
            def log_message(self,*args): pass
            def reply(self,status,value):
                raw=json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            def do_GET(self):
                try:
                    url=urlsplit(self.path)
                    require(url.path=="/api/events" and self.headers.get("Authorization")=="Bearer "+TOKEN,
                            "invalid synthetic source request")
                    after=parse_qs(url.query).get("after_seq",["0"])
                    require(len(after)==1 and re.fullmatch(r"[0-9]{1,8}",after[0]),"invalid cursor")
                    self.reply(200,fixture.source(int(after[0])))
                except (ValueError,TypeError,OSError):
                    fixture.fail("source")
                    self.reply(400,{"error":"fixture refused"})
            def do_POST(self):
                try:
                    match=re.fullmatch(r"/hook/([1-5])",self.path)
                    size=int(self.headers.get("Content-Length","0"))
                    require(match is not None and 0<size<=1048576,"invalid fixture receipt")
                    fixture.receive(int(match.group(1)),json.loads(self.rfile.read(size)))
                    self.reply(200,{"ok":True})
                except (ValueError,TypeError,OSError):
                    fixture.fail("receiver")
                    self.reply(400,{"error":"fixture refused"})
        return Handler


@contextmanager
def serve(fixture):
    server=ThreadingHTTPServer(("127.0.0.1",0),fixture.handler())
    server.daemon_threads=False
    worker=threading.Thread(target=server.serve_forever,daemon=True)
    worker.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=5)


def rows(folder,name):
    with (folder/(name+".jsonl")).open() as stream:
        return [json.loads(line) for line in stream]


def percentile(values,p):
    return sorted(values)[math.ceil(len(values)*p/100)-1]/1e6


def reduce(folder,start,burst_end,soak,end):
    require(start<burst_end<=soak and DURATION*NS<=end-soak<=DURATION*NS+DRAIN,
            "incomplete soak")
    offers={}
    for row in rows(folder,"source"):
        seq,t=row["seq"],row["t_ns"]
        require(type(seq) is int and 1<=seq<=TOTAL and seq not in offers and start<=t<=end,
                "invalid source evidence")
        if seq<=BURST:
            require(t<=burst_end,"late burst offer")
        else:
            due=soak+((seq-BURST)*NS+RATE-1)//RATE
            require(due<=t<=due+MAX_GAP,"continuous workload offer gap")
        offers[seq]=t
    require(len(offers)==TOTAL,"source incomplete")
    receipts={}
    duplicate=0
    for row in rows(folder,"receiver"):
        seq,route,t=row["seq"],row["route"],row["t_ns"]
        require(type(seq) is int and seq in offers and type(route) is int and 1<=route<=ROUTES
                and offers[seq]<=t<=end,"invalid receiver evidence")
        key=(seq,route)
        if key in receipts: duplicate+=1
        else: receipts[key]=t
    missing=TOTAL*ROUTES-len(receipts)
    require(not missing and not duplicate and not rows(folder,"failures"),"loss, duplicate or failure")
    last=max(t for (seq,route),t in receipts.items() if seq<=BURST)
    require(0<=burst_end-last<=MAX_GAP,"burst completion boundary differs")
    samples=rows(folder,"resources")
    require(len(samples)>=3 and samples[0]["t_ns"]==start and samples[-1]["t_ns"]==end,
            "resource evidence incomplete")
    identities=None
    prev=None
    for row in samples:
        require(set(row["services"])==set(SERVICES),"service scope differs")
        if prev:
            require(0<row["t_ns"]-prev["t_ns"]<=MAX_GAP,"resource sample gap")
        current={}
        for name in SERVICES:
            item=row["services"][name]
            current[name]=item["identity"]
            require(bool(item["identity"]) and all(type(item[k]) is int for k in ("cpu_ns","peak_bytes","rss_bytes"))
                    and item["cpu_ns"]>=0 and item["peak_bytes"]>0 and item["rss_bytes"]>0,"invalid resources")
            if prev:
                old=prev["services"][name]
                require(item["cpu_ns"]>=old["cpu_ns"] and item["peak_bytes"]>=old["peak_bytes"],
                        "resource counter reset")
        require(len(set(current.values()))==2,"service identity overlap")
        if identities is None: identities=current
        require(current==identities,"service restarted")
        prev=row
    at={row["t_ns"]:row for row in samples}
    require(soak in at and burst_end in at,"phase sample missing")
    rss=lambda row:sum(v["rss_bytes"] for v in row["services"].values())
    base=rss(at[soak])
    growth=max(0,max(rss(row) for row in samples if row["t_ns"]>=soak)-base)/base
    cpu=sum(at[burst_end]["services"][k]["cpu_ns"]-samples[0]["services"][k]["cpu_ns"] for k in SERVICES)
    require(cpu>0,"CPU measurement absent")
    require(growth<=.10,"RSS growth exceeds 10 percent")
    lat=[t-offers[seq] for (seq,route),t in receipts.items() if seq<=BURST]
    return {"source_events":TOTAL,"deliveries":len(receipts),"routes":ROUTES,"failures":0,"duplicates":0,
            "missing":0,"burst_eps":BURST*NS/(burst_end-start),"soak_offered_eps":RATE,
            "soak_seconds":(end-soak)/NS,"latency_ms":{f"p{x}":percentile(lat,x) for x in (50,95,99)},
            "cpu_ns_per_burst_event":cpu/BURST,
            "peak_bytes_sum":sum(v["peak_bytes"] for v in samples[-1]["services"].values()),
            "rss_growth_fraction":growth,"samples":len(samples)}
