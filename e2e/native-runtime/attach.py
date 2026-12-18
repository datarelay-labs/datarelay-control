"""Attach the existing wire oracle to a freshly installed hosted candidate.

Only the canonical disposable qualification endpoint is accepted. No
standalone product start, migration, seed, or database reset occurs here.
The existing driver creates fixture resources and rotates the disposable
seed administrator; therefore this is never a production diagnostic.
"""
import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

HERE=Path(__file__).resolve().parent
REPO=HERE.parents[1]
sys.path.insert(0,str(REPO/"e2e/native-install"))
from qualification_artifacts import identity, VERSIONS
from qualify_initial import load_operator, require, root_binding, run

INSTALL=Path("/opt/datarelay-control")
CONFIG=Path("/etc/datarelay-control/datarelay-control.env")
CA=INSTALL/".install-tls.crt"
FIXTURES=Path("/var/lib/datarelay-control/native-qualification-fixtures")
URL="https://localhost:18443"
PORTS=(28791,28792,28793,28794,28795)


def endpoint(url,path):
    require(url==URL and path==CONFIG,"attach accepts only the canonical disposable endpoint")


def validate_values(values):
    parsed=urlsplit(values["DATABASE_URL"])
    require((parsed.scheme,parsed.hostname,parsed.port,parsed.username,parsed.path,parsed.query)==
            ("postgresql","127.0.0.1",55433,"datarelay_control","/datarelay_control",""),
            "attach database is not the dedicated fixture")
    require(values.get("GDC_DEPLOYMENT_MODE")=="native" and values.get("APP_ENV")=="production"
            and values.get("REQUIRE_AUTH")=="true" and bool(values.get("GDC_PROTECTION_HASH_SALT")),
            "attach runtime configuration differs")
    return {"DATABASE_URL":values["DATABASE_URL"],
            "GDC_PROTECTION_HASH_SALT":values["GDC_PROTECTION_HASH_SALT"],
            "GDC_SEED_ADMIN_PASSWORD":values.get("GDC_SEED_ADMIN_PASSWORD","admin"),
            "NRE_ADMIN_NEW_PASSWORD":"Nre-"+secrets.token_urlsafe(32)}


def installed_processes():
    result={}
    for unit in ("datarelay-control-api.service","datarelay-control-scheduler.service"):
        state=dict(line.split("=",1) for line in run(["systemctl","show","--property=ActiveState,MainPID,InvocationID",unit]).splitlines())
        require(state["ActiveState"]=="active" and int(state["MainPID"])>0 and len(state["InvocationID"])==32,
                "installed runtime process not active")
        result[unit]=state
    return result


def private_run(args,env,log,*,timeout):
    with log.open("xb") as stream:
        p=subprocess.run(args,env=env,stdout=stream,stderr=subprocess.STDOUT,timeout=timeout)
    require(p.returncode==0,"native attach subprocess failed")


def admit(url,config):
    ctx=identity()
    require(os.geteuid()==0,"hosted attach requires root")
    endpoint(url,config)
    require(run(["git","-c","safe.directory="+str(REPO),"-C",str(REPO),"rev-parse","HEAD"])==ctx["commit"],
            "attach checkout differs")
    require(not run(["git","-c","safe.directory="+str(REPO),"-C",str(REPO),"status","--porcelain"]),
            "attach checkout is dirty")
    operator=load_operator()
    h=operator.host
    record=h.committed_install_record(INSTALL,Path("/var/lib/datarelay-control"))
    require(record["version"]==VERSIONS[0] and record["mode"]=="dedicated","attach requires initial dedicated candidate")
    release=(INSTALL/"current").resolve(strict=True)
    require(release==INSTALL/"releases"/VERSIONS[0],"attach release pointer differs")
    build=json.loads((release/"app/BUILD_IDENTITY.json").read_text())
    require(build["git_sha"]==ctx["commit"] and build["git_dirty"] is False,"attach installed commit differs")
    host=h.tx.read_json(INSTALL/".install-host.json")
    require(h.same_identity(release,host["release_identity"])
            and h.prepare.sealed_tree_digest(release)==host["release_tree_sha256"],
            "attach installed release seal differs")
    require(h.same_identity(config,host["config_identity"]) and h.packages.digest(config)==host["config_sha256"]
            and h.same_identity(CA,host["tls_trust"]["identity"]) and h.packages.digest(CA)==host["tls_trust"]["sha256"],
            "attach installed configuration or trust differs")
    values=h.database.read_config(release,config)
    env={"PATH":"/usr/bin:/bin","LC_ALL":"C.UTF-8","PYTHONDONTWRITEBYTECODE":"1",
         **validate_values(values)}
    py=str(release/"venv/bin/python")
    # Read-only fixture admission before any API mutation. Never reset
    # a database, or reuse a fixture with existing streams/connectors.
    catalog= subprocess.run([py,"-I","-c","""import os,psycopg2
with psycopg2.connect(os.environ["DATABASE_URL"]) as c:
    c.set_session(readonly=True)
    with c.cursor() as q:
        for table in ("connectors","streams","routes","destinations"):
            q.execute("SELECT count(*) FROM "+table)
            if q.fetchone()[0]!=0: raise SystemExit(3)
"""],env=env,capture_output=True,timeout=30)
    require(catalog.returncode==0,"attach fixture catalog is not empty")
    require(h.nginx.verify_https(port=18443,server_name="_",cert=CA,password=None),"attach HTTPS health differs")
    return ctx,env,py,installed_processes(),root_binding()


def attach(url,config,evidence):
    ctx,env,py,process,binding=admit(url,config)
    evidence.mkdir(mode=0o700,exist_ok=False)
    capture=evidence/"capture"
    capture.mkdir(mode=0o700)
    FIXTURES.mkdir(mode=0o755,exist_ok=False)
    cert=FIXTURES/"source-ca.crt"
    with tempfile.TemporaryDirectory(prefix="native-runtime-attach-") as tmp:
        key=Path(tmp)/"tls.key"
        private_run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","1",
                     "-subj","/CN=127.0.0.1","-addext","subjectAltName=IP:127.0.0.1",
                     "-keyout",str(key),"-out",str(cert)],env,evidence/"openssl.log",timeout=30)
        cert.chmod(0o644)
        args=["--source-port",str(PORTS[0]),"--webhook-port",str(PORTS[1]),"--tcp-port",str(PORTS[2]),
              "--udp-port",str(PORTS[3]),"--tls-port",str(PORTS[4])]
        with (evidence/"fixture.log").open("xb") as log:
            proc=subprocess.Popen([py,"-I",str(HERE/"fixtures.py"),"--out",str(capture),*args,
                                  "--tls-cert",str(cert),"--tls-key",str(key)],env={"PATH":"/usr/bin:/bin","LC_ALL":"C.UTF-8"},
                                  stdout=log,stderr=subprocess.STDOUT)
            try:
                for _ in range(60):
                    require(proc.poll() is None,"fixture process exited")
                    if (capture/"fixtures.ready").is_file(): break
                    time.sleep(.25)
                else: raise RuntimeError("fixture listeners not ready")
                private_run([py,"-I",str(HERE/"driver.py"),"--api",url,"--api-ca",str(CA),
                    "--capture",str(capture),"--evidence",str(evidence),
                    "--source-url",f"http://127.0.0.1:{PORTS[0]}","--webhook-url",f"http://127.0.0.1:{PORTS[1]}",
                    "--tcp-port",str(PORTS[2]),"--udp-port",str(PORTS[3]),"--tls-port",str(PORTS[4]),
                    "--tls-ca",str(cert)],env,evidence/"driver.log",timeout=360)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try: proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=10)
    result=json.loads((evidence/"report.json").read_text())
    require(result["failed"]==0 and len(result["checks"])>0 and set(result["ids"]["routes"])==set("ABCDE"),
            "installed wire oracle did not pass")
    require(installed_processes()==process and root_binding()==binding,
            "attach restarted or modified the installed lifecycle")
    (evidence/"attach-result.json").write_text(json.dumps({**ctx,"mode":"installed-https",
        "checks":len(result["checks"]),"failed":0,"routes":5,"same_service_processes":True},sort_keys=True)+"\n")
    # Keep the fixture CA (the test destination references it) and private
    # evidence until this disposable runner is discarded. No product
    # process or customer resources are removed by attach.


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--attach-url",required=True)
    p.add_argument("--attach-env",type=Path,required=True)
    p.add_argument("--evidence",type=Path,required=True)
    a=p.parse_args()
    attach(a.attach_url,a.attach_env,a.evidence)


if __name__=="__main__":
    main()
