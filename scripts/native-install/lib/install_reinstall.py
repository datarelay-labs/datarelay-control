"""Protected retained-data release preparation; no activation or database writes."""
from pathlib import Path
import os

import install_host as host
import install_transaction as tx
import install_upgrade as upgrade

RECEIPT="reinstall.json"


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
        moved=evidence/"retained-root"
        original=uninstall["plan"]
        if (not host.same_identity(moved,original["root_identity"])
                or not host.same_identity(evidence.parent,original["root_parent_identity"])):
            raise tx.RecoveryRequired("retained historical root differs")
        path=moved/".install-host.json"
        binding=next(item for item in original["root_inventory"] if item["name"]==path.name)
        if (not host.same_identity(path,binding["identity"])
                or upgrade.digest(tx.read_json(path))!=binding["receipt_sha256"]
                or host.exists(evidence/"purge.json")):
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

    def _retained_checks(self,row,payload,workspace):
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
        host.backup.require_no_other_sessions(url)
        if host.packages.planner.plan(payload/"debs",workspace,mode=plan["mode"])["install_actions"]:
            raise tx.RecoveryRequired("retained package closure differs")
        if not b.units.uninstall_unloaded():
            raise tx.RecoveryRequired("retained runtime appeared")
        from install_purge import account_state,require_idle_account
        base=tx.read_json(host.protected_uninstall_evidence(host.ROOT)/"retained-root"/".install-host.json")
        uid,gid=base["service_uid"],base["service_gid"]
        if account_state()!={"user":{"uid":uid,"gid":gid,"home":str(host.STATE),"shell":"/usr/sbin/nologin"},"group":gid}:
            raise tx.RecoveryRequired("retained account differs")
        require_idle_account(uid,gid)
        for name,item in base["directories"].items():
            path=Path(name)
            if path!=host.ROOT/"releases" and not host.same_identity(path,item["identity"]):
                raise tx.RecoveryRequired("retained directory differs")
        for path,key in ((host.STATE/"install-state.json","state_file"),
                         (host.STATE/"tls/server.crt","tls_server_crt"),(host.STATE/"tls/server.key","tls_server_key")):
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
