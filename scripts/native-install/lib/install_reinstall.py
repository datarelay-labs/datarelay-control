"""Protected retained-data release preparation; no activation or database writes."""
from pathlib import Path
import os
import hashlib
import json
import stat

import install_host as host
import install_transaction as tx
import install_upgrade as upgrade

RECEIPT="reinstall.json"
ACTIVATION="activation.json"
PHASES=("retained-admission","packages","units","nginx","activation","health","install-state")
PRIOR_STATE="prior-install-state.json"


def archive_path(root,stage_sha):
    if not tx.DIGEST.fullmatch(stage_sha):
        raise tx.RecoveryRequired("invalid retained stage digest")
    return root.parent/(host.uninstall_evidence_dir(root).name+"-reinstalled-"+stage_sha)


def verify_epoch(root,journal,state,*,pending_evidence=None):
    """Verify immutable prior lifecycle evidence for a committed new epoch."""
    stage_sha=journal.get("retained_stage_sha256","")
    archive=archive_path(root,stage_sha)
    if state.get("retained_stage_sha256")!=stage_sha:
        raise tx.RecoveryRequired("retained epoch host binding differs")
    evidence=archive if pending_evidence is None else pending_evidence
    if pending_evidence is not None and evidence!=host.uninstall_evidence_dir(root):
        raise tx.RecoveryRequired("retained epoch pending evidence differs")
    evidence=tx.protected_dir(evidence)
    if stat.S_IMODE(evidence.stat().st_mode)!=0o700:
        raise tx.RecoveryRequired("retained epoch evidence mode differs")
    if {p.name for p in evidence.iterdir()}!={".install.lock","receipt.json","retained-root",RECEIPT,ACTIVATION,PRIOR_STATE}:
        raise tx.RecoveryRequired("retained epoch archive inventory differs")
    stage=tx.read_json(evidence/RECEIPT)
    activation=tx.read_json(evidence/ACTIVATION)
    uninstall=tx.read_json(evidence/"receipt.json")
    if (upgrade.digest(stage)!=stage_sha or stage["phase"]!="STAGED"
            or stage["plan"]["uninstall_receipt_sha256"]!=upgrade.digest(uninstall)
            or activation.get("stage_sha256")!=stage_sha or activation.get("completed")!=list(PHASES)
            or activation.get("intent") is not None or activation.get("verified") is not True
            or activation.get("journal_sha256")!=upgrade.digest(journal)
            or stage["plan"]["active"]!=upgrade.release_identity(journal["version"],journal["artifact_sha256"])):
        raise tx.RecoveryRequired("retained epoch archive binding differs")
    prior=verify_prior_root(evidence,uninstall)
    if host.packages.digest(evidence/PRIOR_STATE)!=prior["projection_sha256"]:
        raise tx.RecoveryRequired("retained prior projection archive differs")
    tx.read_json(evidence/PRIOR_STATE)
    return archive



def verify_prior_root(evidence,uninstall):
    """Check the exact preserved original root inventory and all release seals."""
    plan=uninstall["plan"]
    moved=evidence/"retained-root"
    if (not host.same_identity(moved,plan["root_identity"])
            or not host.same_identity(evidence.parent,plan["root_parent_identity"])):
        raise tx.RecoveryRequired("retained historical root differs")
    names={item["name"] for item in plan["root_inventory"]}|{"releases"}
    allowed=names|{host.archived_release_seal_path(moved,item["tree_sha256"]).name for item in plan["releases"]}
    actual={p.name for p in moved.iterdir()}
    if not names<=actual or not actual<=allowed:
        raise tx.RecoveryRequired("retained historical inventory differs")
    if (not host.same_identity(moved/"releases",plan["releases_parent_identity"])
            or list((moved/"releases").iterdir())):
        raise tx.RecoveryRequired("retained historical release inventory differs")
    for item in plan["root_inventory"]:
        path=moved/item["name"]
        if not host.same_identity(path,item["identity"]):
            raise tx.RecoveryRequired("retained historical resource identity differs")
        if "receipt_identity" in item:
            inner=path/".install-packages.json"
            if ({p.name for p in path.iterdir()}!={inner.name}
                    or not host.same_identity(inner,item["receipt_identity"])
                    or upgrade.digest(tx.read_json(inner))!=item["receipt_sha256"]):
                raise tx.RecoveryRequired("retained historical package evidence differs")
        elif "receipt_sha256" in item and upgrade.digest(tx.read_json(path))!=item["receipt_sha256"]:
            raise tx.RecoveryRequired("retained historical receipt differs")
        elif "sha256" in item and host.packages.digest(path)!=item["sha256"]:
            raise tx.RecoveryRequired("retained historical evidence differs")
    for item in plan["releases"]:
        host.read_archived_release_seal(moved,item["tree_sha256"])
    return tx.read_json(moved/".install-host.json")


class RetainedStage:
    def __init__(self,backend):
        self.backend=backend

    def _verify(self):
        tx.protected_dir(self.backend.payload)
        host.prepare.verifier.verify_inventory(self.backend.payload)

    def _inputs(self,plan,*,active_payload,active_doc,active_workspace):
        b=self.backend
        if plan["active"]==plan["original"]:
            if any(x is not None for x in (active_payload,active_doc,active_workspace)):
                raise tx.RecoveryRequired("unexpected retained active inputs")
            payload,doc,workspace=b.payload,b.doc,b.workspace
        else:
            if any(x is None for x in (active_payload,active_doc,active_workspace)):
                raise tx.RecoveryRequired("retained active bundle required")
            payload,doc,workspace=active_payload,active_doc,active_workspace
        if (upgrade.release_identity(doc["version"],doc["artifact_sha256"])!=plan["active"]
                or host.verified_payload_digest(payload)!=plan["payload_sha256"]):
            raise tx.RecoveryRequired("retained active bundle differs")
        return payload,doc,workspace

    def _read(self,evidence):
        row=tx.read_json(evidence/RECEIPT)
        plan=row["plan"]
        uninstall=self.backend._uninstall_receipt(evidence)
        if (set(row)!={"schema_version","plan","phase","root_identity","releases_identity",
                      "lock_identity","release_identity","release_tree_sha256"}
                or row["schema_version"]!=1 or uninstall["phase"]!="COMPLETE"
                or plan["uninstall_receipt_sha256"]!=upgrade.digest(uninstall)
                or plan["original"]!=uninstall["plan"]["original"]
                or plan["active"]!=uninstall["plan"]["active_artifact"]
                or plan["database_identity"]!=uninstall["plan"]["retained_database"]
                or plan["revision"]!=uninstall["plan"]["retained_revision"]
                or upgrade.digest({k:v for k,v in plan.items() if k!="reinstall_plan_sha256"})!=plan["reinstall_plan_sha256"]
                or row["phase"] not in ("CREATING","PREPARING","PREPARED","STAGED")):
            raise tx.RecoveryRequired("retained stage receipt differs")
        verify_prior_root(evidence,uninstall)
        if host.exists(evidence/"purge.json"):
            raise tx.RecoveryRequired("retained historical receipt differs")
        if row["phase"] in ("PREPARED","STAGED") and (
                any(row[k] is None for k in ("root_identity","releases_identity","lock_identity","release_identity"))
                or not tx.DIGEST.fullmatch(row["release_tree_sha256"] or "")):
            raise tx.RecoveryRequired("retained stage seal unavailable")
        return row

    def _result(self,row):
        return {"status":"STAGED" if row["phase"]=="STAGED" else "RECOVERY_REQUIRED",
                "phase":row["phase"],"receipt_sha256":upgrade.digest(row),
                "plan_sha256":row["plan"]["reinstall_plan_sha256"],"activation_authorized":False}

    def status(self):
        self._verify()
        evidence=host.protected_uninstall_evidence(host.ROOT)
        with tx.exclusive(evidence):
            return self._result(self._read(evidence))

    def _retained_checks(self,row,payload,workspace,*,runtime=False,projection=False):
        b=self.backend
        plan=row["plan"]
        config=plan["configuration"]
        if not host.same_identity(b.config,config["identity"]) or host.packages.digest(b.config)!=config["sha256"]:
            raise tx.RecoveryRequired("retained configuration differs")
        if b.retained_database_identity(payload/"release")!=plan["database_identity"]:
            raise tx.RecoveryRequired("retained database instance differs")
        url=host.database.read_config(payload/"release",b.config)["DATABASE_URL"]
        if not b.dedicated and url!=b.database_url:
            raise tx.RecoveryRequired("retained external endpoint differs")
        host.backup.verify_restored_revision(host.backup.connection_env(url),plan["revision"])
        if not runtime:
            host.backup.require_no_other_sessions(url)
        if host.packages.planner.plan(payload/"debs",workspace,mode=plan["mode"])["install_actions"]:
            raise tx.RecoveryRequired("retained package closure differs")
        if not runtime and not b.units.uninstall_unloaded():
            raise tx.RecoveryRequired("retained runtime appeared")
        from install_purge import account_state,require_idle_account
        base=tx.read_json(host.protected_uninstall_evidence(host.ROOT)/"retained-root"/".install-host.json")
        uid,gid=base["service_uid"],base["service_gid"]
        if account_state()!={"user":{"uid":uid,"gid":gid,"home":str(host.STATE),"shell":"/usr/sbin/nologin"},"group":gid}:
            raise tx.RecoveryRequired("retained account differs")
        if not runtime:
            require_idle_account(uid,gid)
        if b.dedicated:
            if (not host.same_identity(host.PGDATA,base["pgdata_identity"])
                    or not host.same_identity(host.PGCONF,base["pgconf_identity"])):
                raise tx.RecoveryRequired("retained dedicated cluster paths differ")
        if host.exists(host.RUNTIME):
            # tmpfiles must not normalize a foreign or substituted directory.
            modes={"locks":0o750,"runtime":0o750,"tmp":0o700}
            host.require_unmounted_tree(host.RUNTIME)
            for path,mode in [(host.RUNTIME,0o750),*((host.RUNTIME/name,mode) for name,mode in modes.items())]:
                if not host.exists(path):
                    continue
                info=path.lstat()
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid!=uid or info.st_gid!=gid
                        or stat.S_IMODE(info.st_mode)!=mode):
                    raise tx.RecoveryRequired("retained runtime directory differs")
            if {path.name for path in host.RUNTIME.iterdir()}-modes.keys():
                raise tx.RecoveryRequired("retained runtime contains unknown entries")
        for name,item in base["directories"].items():
            path=Path(name)
            if path!=host.ROOT/"releases" and not host.same_identity(path,item["identity"]):
                raise tx.RecoveryRequired("retained directory differs")
        base=host.live_tls_state(base)
        for path,key in ((host.STATE/"install-state.json","state_file"),
                         (host.STATE/"tls/server.crt","tls_server_crt"),(host.STATE/"tls/server.key","tls_server_key")):
            if key=="state_file" and projection:
                continue
            ident=base[key] if key=="state_file" else base[key]["identity"]
            sha=base["projection_sha256"] if key=="state_file" else base[key]["sha256"]
            if not host.same_identity(path,ident) or host.packages.digest(path)!=sha:
                raise tx.RecoveryRequired("retained state or TLS differs")

    def _verify_prepared(self,evidence,row,payload,workspace):
        if not host.same_identity(host.ROOT,row["root_identity"]):
            raise tx.RecoveryRequired("retained stage root differs")
        parent=host.ROOT/"releases"
        release=parent/row["plan"]["active"]["version"]
        if (not host.same_identity(parent,row["releases_identity"])
                or not host.same_identity(host.ROOT/".install.lock",row["lock_identity"])
                or {p.name for p in host.ROOT.iterdir()}!={".install.lock","releases"}
                or {p.name for p in parent.iterdir()}!={release.name}
                or not host.same_identity(release,row["release_identity"])
                or host.prepare.sealed_tree_digest(release)!=row["release_tree_sha256"]):
            raise tx.RecoveryRequired("retained prepared release differs")
        host.require_unmounted_tree(host.ROOT)
        self._retained_checks(row,payload,workspace)
        report=host.database.migration_check(release,self.backend.config,fresh=False)
        if report["repo_heads"]!=[row["plan"]["revision"]] or report["db_revision_is_head"] is not True:
            raise tx.RecoveryRequired("retained canonical migration graph differs")
        if row["phase"]!="STAGED":
            row["phase"]="STAGED"
            tx.atomic_json(evidence/RECEIPT,row)
        return self._result(row)

    def stage(self,*,expected_plan_sha256,confirm,writers_quiesced,active_payload=None,
              active_doc=None,active_workspace=None,active_trust=None):
        if confirm!="REINSTALL" or writers_quiesced is not True:
            raise ValueError("explicit REINSTALL and writer exclusion required")
        self._verify()
        evidence=host.protected_uninstall_evidence(host.ROOT)
        with tx.exclusive(evidence):
            if host.exists(evidence/RECEIPT):
                raise tx.RecoveryRequired("retained stage already recorded")
            inputs=dict(active_payload=active_payload,active_doc=active_doc,active_workspace=active_workspace)
            plan=self.backend._plan_retained_reinstall_locked(evidence,**inputs)
            if plan["reinstall_plan_sha256"]!=expected_plan_sha256:
                raise tx.RecoveryRequired("retained reinstall plan changed")
            payload,doc,workspace=self._inputs(plan,**inputs)
            trust=self.backend.trust if plan["active"]==plan["original"] else active_trust
            if not isinstance(trust,dict):
                raise tx.RecoveryRequired("retained active trust required")
            row={"schema_version":1,"plan":plan,"phase":"CREATING","root_identity":None,
                 "releases_identity":None,"lock_identity":None,"release_identity":None,"release_tree_sha256":None}
            tx.atomic_json(evidence/RECEIPT,row,replace=False)
            tx.protected_dir(host.ROOT.parent)
            row["root_identity"]=host.create_directory(host.ROOT,os.geteuid(),os.getegid(),0o755)
            with tx.exclusive(host.ROOT):
                row["lock_identity"]=host.identity(host.ROOT/".install.lock")
                parent=host.ROOT/"releases"
                row["releases_identity"]=host.create_directory(parent,os.geteuid(),os.getegid(),0o755)
                row["phase"]="PREPARING"
                tx.atomic_json(evidence/RECEIPT,row)
                release=parent/doc["version"]
                result=host.prepare.prepare_candidate(release,payload,doc,**trust)
                if result["canonical"]["signature_verified"] is not True:
                    raise tx.RecoveryRequired("retained release signature not verified")
                row["release_identity"]=host.identity(release)
                row["release_tree_sha256"]=host.prepare.sealed_tree_digest(release)
                row["phase"]="PREPARED"
                tx.atomic_json(evidence/RECEIPT,row)
                return self._verify_prepared(evidence,self._read(evidence),payload,workspace)

    def reconcile(self,*,expected_receipt_sha256,confirm,writers_quiesced,active_payload=None,
                  active_doc=None,active_workspace=None):
        if confirm!="REINSTALL" or writers_quiesced is not True:
            raise ValueError("explicit REINSTALL and writer exclusion required")
        self._verify()
        evidence=host.protected_uninstall_evidence(host.ROOT)
        with tx.exclusive(evidence):
            row=self._read(evidence)
            if host.exists(evidence/ACTIVATION):
                raise tx.RecoveryRequired("activation requires separate reconciliation")
            if upgrade.digest(row)!=expected_receipt_sha256:
                raise tx.RecoveryRequired("retained stage receipt changed")
            if row["phase"] not in ("PREPARED","STAGED"):
                raise tx.RecoveryRequired("unverified preparation requires operator reconciliation")
            payload,_,workspace=self._inputs(row["plan"],active_payload=active_payload,
                active_doc=active_doc,active_workspace=active_workspace)
            if (not host.same_identity(host.ROOT,row["root_identity"])
                    or not host.same_identity(host.ROOT/".install.lock",row["lock_identity"])):
                raise tx.RecoveryRequired("retained stage root or lock differs")
            with tx.exclusive(host.ROOT):
                return self._verify_prepared(evidence,row,payload,workspace)

class RetainedActivation(RetainedStage):
    """A new installation epoch, with an external write-ahead receipt.

    No fresh provisioning callbacks are used. An uncertain effect is
    admitted only when all its readbacks are independently complete.
    """

    def _backend(self,stage,payload,doc,workspace,trust):
        plan={**self.backend.plan,"packages":[]}
        return host.FreshHost(payload,workspace,doc,plan,trust,database_url=self.backend.database_url)

    def _admit_ports(self,b,release):
        spec=host.importlib.util.spec_from_file_location("retained_install_plan",host.HERE/"install-plan.py")
        admission=host.importlib.util.module_from_spec(spec)
        spec.loader.exec_module(admission)
        listeners=admission.parse_listeners(admission.read_command(["ss","-Hltnp"]))
        # The retained dedicated cluster is already separately verified.
        # Only the application and proxy listeners are being re-admitted.
        admission.check_ports(http=b.plan["http_port"],https=b.plan["https_port"],pg=b.plan["pg_port"],
            name=b.plan["server_name"],reserved=admission.reserved_ports(release),
            listeners=listeners,cluster_ports=set(),mode="external")

    def _read_activation(self,evidence,stage):
        row=tx.read_json(evidence/ACTIVATION)
        if (set(row)!={"schema_version","stage_sha256","completed","intent","verified","journal_sha256"}
                or row["schema_version"]!=1 or row["stage_sha256"]!=upgrade.digest(stage)
                or row["completed"]!=list(PHASES[:len(row["completed"])])
                or row["intent"] is not None and (len(row["completed"])==len(PHASES)
                    or row["intent"]!=PHASES[len(row["completed"])])
                or type(row["verified"]) is not bool
                or row["verified"] and (row["completed"]!=list(PHASES) or row["intent"] is not None
                    or not tx.DIGEST.fullmatch(row["journal_sha256"] or ""))):
            raise tx.RecoveryRequired("retained activation receipt differs")
        return row

    def status(self):
        self._verify()
        evidence=host.protected_uninstall_evidence(host.ROOT)
        with tx.exclusive(evidence):
            stage=self._read(evidence)
            if not host.exists(evidence/ACTIVATION):
                return self._result(stage)
            row=self._read_activation(evidence,stage)
            return {"status":"RECOVERY_REQUIRED","phase":"ARCHIVE" if row["verified"] else row["intent"] or "ACTIVATION",
                    "receipt_sha256":upgrade.digest(row),"completed":row["completed"],
                    "activation_authorized":False}

    def execute(self,*,expected_receipt_sha256,confirm,writers_quiesced,reconcile=False,
                active_payload=None,active_doc=None,active_workspace=None,active_trust=None):
        if confirm!="REINSTALL" or writers_quiesced is not True:
            raise ValueError("explicit REINSTALL and writer exclusion required")
        self._verify()
        evidence=host.protected_uninstall_evidence(host.ROOT)
        with tx.exclusive(evidence):
            stage=self._read(evidence)
            if stage["phase"]!="STAGED":
                raise tx.RecoveryRequired("retained release not staged")
            inputs=dict(active_payload=active_payload,active_doc=active_doc,active_workspace=active_workspace)
            payload,doc,workspace=self._inputs(stage["plan"],**inputs)
            trust=self.backend.trust if stage["plan"]["active"]==stage["plan"]["original"] else active_trust
            if not isinstance(trust,dict):
                raise tx.RecoveryRequired("retained active trust required")
            if (not host.same_identity(host.ROOT,stage["root_identity"])
                    or not host.same_identity(host.ROOT/".install.lock",stage["lock_identity"])):
                raise tx.RecoveryRequired("retained activation root or lock differs")
            with tx.exclusive(host.ROOT):
                if reconcile:
                    row=self._read_activation(evidence,stage)
                    if upgrade.digest(row)!=expected_receipt_sha256:
                        raise tx.RecoveryRequired("retained activation receipt changed")
                else:
                    if host.exists(evidence/ACTIVATION) or upgrade.digest(stage)!=expected_receipt_sha256:
                        raise tx.RecoveryRequired("retained stage changed or activation already begun")
                    self._verify_prepared(evidence,stage,payload,workspace)
                    row={"schema_version":1,"stage_sha256":upgrade.digest(stage),"completed":[],
                         "intent":None,"verified":False,"journal_sha256":None}
                    tx.atomic_json(evidence/ACTIVATION,row,replace=False)
                b=self._backend(stage,payload,doc,workspace,trust)
                return self._run(evidence,stage,row,b,payload,workspace)

    def _run(self,evidence,stage,row,b,payload,workspace):
        plan=stage["plan"]
        root=host.ROOT
        # A certificate regenerated before uninstall becomes the new baseline.
        base=host.live_tls_state(tx.read_json(evidence/"retained-root"/".install-host.json"))
        release=root/"releases"/plan["active"]["version"]
        stage_sha=upgrade.digest(stage)
        if (not host.same_identity(root,stage["root_identity"])
                or not host.same_identity(root/"releases",stage["releases_identity"])
                or not host.same_identity(root/".install.lock",stage["lock_identity"])
                or not host.same_identity(release,stage["release_identity"])
                or host.prepare.sealed_tree_digest(release)!=stage["release_tree_sha256"]
                or {p.name for p in (root/"releases").iterdir()}!={release.name}):
            raise tx.RecoveryRequired("retained release changed")
        host.require_unmounted_tree(root)
        allowed={".install.lock","releases",".install-host.json",".install-packages.json",
                 ".install-units.json",".install-nginx.json",".install-tls.crt","current",".install-transaction.json"}
        if {p.name for p in root.iterdir()}-allowed:
            raise tx.RecoveryRequired("retained activation root contains unknown files")
        archive=archive_path(root,stage_sha)
        if host.exists(archive):
            raise tx.RecoveryRequired("retained epoch archive already exists")
        # Before any new effect, recheck original resources. After units or
        # services may be present, the phase-specific checks below bind them.
        advanced=("units" in row["completed"] or row["intent"] in PHASES[2:])
        projected=("install-state" in row["completed"] or row["intent"]=="install-state")
        self._retained_checks(stage,payload,workspace,runtime=advanced,projection=projected)
        report=host.database.migration_check(release,b.config,fresh=False)
        if report["repo_heads"]!=[plan["revision"]] or report["db_revision_is_head"] is not True:
            raise tx.RecoveryRequired("retained graph changed")
        if "activation" not in row["completed"] and row["intent"] not in PHASES[4:]:
            self._admit_ports(b,release)
        journal={"schema_version":1,"operation":"retained-reinstall","version":b.doc["version"],
                 "artifact_sha256":b.doc["artifact_sha256"],"plan_sha256":host.plan_digest(b.plan),
                 "mode":b.plan["mode"],"status":"COMMITTED","retained_stage_sha256":stage_sha,
                 "phases":[{"name":name,"status":"APPLIED"} for name in PHASES]}
        old_projection=evidence/PRIOR_STATE
        prior_site=self.backend._uninstall_receipt(evidence)["plan"]["nginx_site"]
        cert=host.STATE/"tls/server.crt"
        key=host.STATE/"tls/server.key"
        # The conf.d site is the candidate's constant stub; the retained
        # helper-owned active site (kept with /etc/datarelay-control) carries
        # the listeners.
        # candidate_python strips its output; the stub ends with one newline.
        site_body=b.candidate_python("from install_nginx import render_stub;print(render_stub())")+"\n"
        if hashlib.sha256(site_body.encode("utf-8")).hexdigest()!=prior_site["sha256"]:
            raise tx.RecoveryRequired("retained canonical nginx configuration differs")
        def expected_base():
            keys=("account","service_uid","service_gid","cluster","pgdata_identity","pgconf_identity",
                  "external_admitted","nginx_existed","default_site","tls_server_crt","tls_server_key","tls_regenerated","state_file")
            state={k:base[k] for k in keys if k in base}
            state.update(schema_version=1,version=b.doc["version"],artifact_sha256=b.doc["artifact_sha256"],
                         plan_sha256=host.plan_digest(b.plan),install_plan=b.plan,
                         retained_stage_sha256=stage_sha,
                         directories={**base["directories"],str(root/"releases"):{"status":"CREATED","identity":stage["releases_identity"]}},
                         release_status="PREPARED",release_identity=stage["release_identity"],
                         release_tree_sha256=stage["release_tree_sha256"],
                         config_identity=plan["configuration"]["identity"],config_sha256=plan["configuration"]["sha256"],
                         migration_verified=True)
            return state
        def verify_base():
            if not host.exists(b.receipt) or not host.exists(old_projection):
                return False
            state=b.read()
            if any(state.get(k)!=v for k,v in expected_base().items()):
                raise tx.RecoveryRequired("retained new host receipt differs")
            if host.packages.digest(old_projection)!=base["projection_sha256"]:
                raise tx.RecoveryRequired("retained prior projection differs")
            return True
        def create_base():
            if host.exists(b.receipt) or host.exists(old_projection):
                raise tx.RecoveryRequired("retained admission already has effects")
            path=host.STATE/"install-state.json"
            body=path.read_bytes()
            if hashlib.sha256(body).hexdigest()!=base["projection_sha256"]:
                raise tx.RecoveryRequired("retained prior projection changed")
            host.exclusive_file(evidence,PRIOR_STATE,body,uid=os.geteuid(),gid=os.getegid(),mode=0o600,
                                directory_identity=host.identity(evidence))
            tx.atomic_json(b.receipt,expected_base(),replace=False)
        def package_ok():
            path=root/".install-packages.json"
            if not host.exists(path): return False
            r=tx.read_json(path)
            return (r.get("schema_version")==2 and r.get("status")=="APPLIED"
                    and r.get("actions")==[] and r.get("effect_started") is False
                    and r.get("before_package_state")==r.get("after_package_state"))
        def units_ok(*,running=False):
            if not host.exists(root/".install-units.json"): return False
            host.services.inspect_published_files(release,root,dedicated=b.dedicated)
            if tx.current_target(root)!="releases/"+release.name:
                return False
            if running:
                states=b.units.maintenance_snapshot()
                return all(states[name]=="active" for name in (host.services.TARGET,host.services.API,host.services.SCHEDULER))
            return b.units.uninstall_stopped()
        def nginx_ok():
            if not host.exists(root/".install-nginx.json") or not host.exists(root/".install-tls.crt"): return False
            state=b.read()
            trust=state.get("tls_trust",{})
            cert=root/".install-tls.crt"
            site=host.nginx.NGINX_DIR/host.nginx.SITE
            if not host.exists(site): return False
            info,sha=host.services.checked_file(site)
            r=tx.read_json(root/".install-nginx.json")
            return (host.same_identity(cert,trust.get("identity")) and host.packages.digest(cert)==trust.get("sha256")
                    and trust.get("sha256")==base["tls_server_crt"]["sha256"]
                    and (info.st_dev,info.st_ino,sha)==(r["device"],r["inode"],r["sha256"])
                    and sha==prior_site["sha256"]
                    and host.nginx.config_valid(host.command("/usr/sbin/nginx","-t")))
        def publish_nginx():
            if any(host.exists(p) for p in (root/".install-tls.crt",root/".install-nginx.json",
                                            host.nginx.NGINX_DIR/host.nginx.SITE)):
                raise tx.RecoveryRequired("retained nginx already has effects")
            body=cert.read_bytes()
            if hashlib.sha256(body).hexdigest()!=base["tls_server_crt"]["sha256"]:
                raise tx.RecoveryRequired("retained certificate changed")
            ident=host.exclusive_file(root,".install-tls.crt",body,uid=os.geteuid(),gid=os.getegid(),mode=0o644,
                                      directory_identity=stage["root_identity"])
            b.update(tls_trust={"identity":ident,"sha256":hashlib.sha256(body).hexdigest()})
            host.nginx.publish_site(host.nginx.NGINX_DIR,root,site_body)
        def runtime_ok():
            if not units_ok(running=True) or not nginx_ok():
                return False
            return b.reinstall_health() is True
        def start_runtime():
            if not units_ok() or not nginx_ok():
                raise tx.RecoveryRequired("retained activation prerequisites differ")
            url=host.database.read_config(release,b.config)["DATABASE_URL"]
            host.backup.require_no_other_sessions(url)
            from install_purge import require_idle_account
            require_idle_account(base["service_uid"],base["service_gid"])
            self._admit_ports(b,release)
            if b.units.activate() is not True:
                raise tx.RecoveryRequired("retained service activation not verified")
            b.checked("/usr/bin/systemctl","reload","nginx",timeout=120)
        def health_ok():
            return runtime_ok() and b.read().get("health_verified") is True and b.read().get("nginx_activation")=="ACTIVE"
        def mark_health():
            if not runtime_ok():
                raise tx.RecoveryRequired("retained HTTPS health differs")
            b.update(health_verified=True,nginx_activation="ACTIVE")
        def projection_ok():
            state=b.read()
            if state.get("final_state")!="VERIFIED": return False
            path=host.STATE/"install-state.json"
            return (host.same_identity(path,state["state_file"]) and host.packages.digest(path)==state["projection_sha256"]
                    and state["resource_receipts"]==host.resource_receipt_digests(root)
                    and b.collect_install_evidence() is not None)
        def publish_projection():
            if host.packages.digest(host.STATE/"install-state.json")!=base["projection_sha256"]:
                raise tx.RecoveryRequired("retained prior projection changed")
            if not b.install_state(last_operation="retained-reinstall"):
                raise tx.RecoveryRequired("retained epoch projection not verified")
        # All phases have independent readbacks. No failed or unknown
        # mutating callback is automatically repeated.
        checks={"retained-admission":verify_base,"packages":package_ok,
                "units":lambda:units_ok(running=("activation" in row["completed"] or row["intent"] in PHASES[4:])),
                "nginx":nginx_ok,"activation":runtime_ok,"health":health_ok,"install-state":projection_ok}
        effects={"retained-admission":create_base,"packages":b.apply_packages,"units":b.units.stage,
                 "nginx":publish_nginx,"activation":start_runtime,"health":mark_health,"install-state":publish_projection}
        for name in row["completed"]:
            if not checks[name]():
                raise tx.RecoveryRequired("retained completed phase differs")
        for name in PHASES[len(row["completed"]):]:
            if row["intent"]==name:
                if not checks[name]():
                    raise tx.RecoveryRequired("retained uncertain effect requires reconciliation")
            else:
                row["intent"]=name
                tx.atomic_json(evidence/ACTIVATION,row)
                outcome=effects[name]()
                if outcome is False or not checks[name]():
                    raise tx.RecoveryRequired("retained effect not independently verified")
            row["completed"].append(name)
            row["intent"]=None
            tx.atomic_json(evidence/ACTIVATION,row)
        path=root/".install-transaction.json"
        if host.exists(path):
            if tx.read_json(path)!=journal:
                raise tx.RecoveryRequired("retained epoch journal differs")
        else:
            tx.atomic_json(path,journal,replace=False)
        if not runtime_ok() or not projection_ok():
            raise tx.RecoveryRequired("retained final health or projection differs")
        if not row["verified"]:
            row["verified"]=True
            row["journal_sha256"]=upgrade.digest(journal)
            tx.atomic_json(evidence/ACTIVATION,row)
        elif row["journal_sha256"]!=upgrade.digest(journal):
            raise tx.RecoveryRequired("retained terminal journal differs")
        host._committed_install_record_locked(root,host.STATE,retained_evidence=evidence)
        if not runtime_ok():
            raise tx.RecoveryRequired("retained final health differs")
        if {p.name for p in evidence.iterdir()}!={".install.lock","receipt.json","retained-root",RECEIPT,ACTIVATION,PRIOR_STATE}:
            raise tx.RecoveryRequired("retained evidence contains unknown entries")
        host.require_unmounted_tree(evidence)
        ident=host.identity(evidence)
        tx.rename_noreplace(evidence,archive)
        tx.sync_dir(archive.parent)
        if not host.same_identity(archive,ident) or host.exists(evidence):
            raise tx.RecoveryRequired("retained archive publication differs")
        host._committed_install_record_locked(root,host.STATE)
        return {"status":"REINSTALLED","active":plan["active"],"archive":str(archive),
                "receipt_sha256":upgrade.digest(row),"database_reused":True}
