"""Internal, explicitly confirmed purge of a verified keep-data uninstall.

All scope derives from the original protected install and uninstall receipts.
Unknown or partial destructive effects are not replayed. Public execution
remains gated until disposable-host qualification.
"""
from __future__ import annotations

import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import socket
import stat
from urllib.parse import urlsplit, unquote

import install_host as host
import install_transaction as tx
import install_upgrade as upgrade

RECEIPT = "purge.json"


def account_state():
    """Observe the exact local service identity, not an arbitrary account."""
    try:
        user=pwd.getpwnam(host.ACCOUNT)
    except KeyError:
        user=None
    try:
        group=grp.getgrnam(host.ACCOUNT)
    except KeyError:
        group=None
    if user is not None:
        local=[line.split(":") for line in Path("/etc/passwd").read_text().splitlines()]
        if sum(row[0]==host.ACCOUNT and len(row)==7 and int(row[2])==user.pw_uid
               and int(row[3])==user.pw_gid for row in local)!=1:
            raise tx.RecoveryRequired("purge account is not exact local identity")
        if any(u.pw_uid==user.pw_uid and u.pw_name!=host.ACCOUNT for u in pwd.getpwall()):
            raise tx.RecoveryRequired("purge account UID shared")
        if any(host.ACCOUNT in g.gr_mem and g.gr_name!=host.ACCOUNT for g in grp.getgrall()):
            raise tx.RecoveryRequired("purge account has supplemental memberships")
    if group is not None:
        local=[line.split(":") for line in Path("/etc/group").read_text().splitlines()]
        if sum(row[0]==host.ACCOUNT and len(row)==4 and int(row[2])==group.gr_gid for row in local)!=1:
            raise tx.RecoveryRequired("purge group is not exact local identity")
        if (any(g.gr_gid==group.gr_gid and g.gr_name!=host.ACCOUNT for g in grp.getgrall())
                or group.gr_mem or any(u.pw_gid==group.gr_gid and u.pw_name!=host.ACCOUNT for u in pwd.getpwall())):
            raise tx.RecoveryRequired("purge group shared")
    return {"user":None if user is None else {"uid":user.pw_uid,"gid":user.pw_gid,
              "home":user.pw_dir,"shell":user.pw_shell},
            "group":None if group is None else group.gr_gid}


def require_idle_account(uid,gid):
    # A different service running with the product UID/GID must not be
    # affected by deleting the local account or its data.
    for path in Path("/proc").iterdir():
        if not path.name.isdecimal():
            continue
        try:
            lines=(path/"status").read_text().splitlines()
        except (FileNotFoundError,ProcessLookupError):
            continue
        fields={line.split(":",1)[0]:line.split(":",1)[1].split()
                for line in lines if line.startswith(("Uid:","Gid:","Groups:"))}
        if uid in map(int,fields.get("Uid",())) or gid in map(int,fields.get("Gid",[])+fields.get("Groups",[])):
            raise tx.RecoveryRequired("purge service identity still in use")


def tree_snapshot(path,allowed_uids,allowed_gids):
    """Bound metadata inventory without reading potentially huge backup contents.

    Refuse links, special files, mounts and unexpected owners. The root
    identity is bound separately; rename changes root ctime only.
    """
    path=Path(path)
    host.require_unmounted_tree(path)
    root_info=path.lstat()
    if (not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid not in allowed_uids
            or root_info.st_gid not in allowed_gids):
        raise tx.RecoveryRequired("purge data root ownership differs")
    digest=hashlib.sha256()
    count=0
    def fail(error):
        raise error
    for directory,dirs,files in os.walk(path,followlinks=False,onerror=fail):
        dirs.sort()
        files.sort()
        for name in sorted(dirs+files):
            entry=Path(directory)/name
            info=entry.lstat()
            if (info.st_dev!=root_info.st_dev or info.st_uid not in allowed_uids
                    or info.st_gid not in allowed_gids
                    or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink==1)):
                raise tx.RecoveryRequired("purge tree contains foreign or unsupported resource")
            data=[str(entry.relative_to(path)),info.st_dev,info.st_ino,info.st_mode,info.st_uid,info.st_gid,
                  info.st_nlink,info.st_size,info.st_mtime_ns,info.st_ctime_ns]
            digest.update((json.dumps(data,separators=(",",":"))+"\n").encode())
            count+=1
    return {"entries":count,"metadata_sha256":digest.hexdigest()}


def cluster_config_parent(expected):
    parent=host.PGCONF.parent
    if any(p.is_symlink() for p in (parent,*parent.parents)):
        raise tx.RecoveryRequired("purge cluster configuration parent linked")
    ident=host.identity(parent)
    if (not parent.is_dir() or ident["uid"] not in (os.geteuid(),expected["uid"])
            or ident["mode"] & 0o022):
        raise tx.RecoveryRequired("purge cluster configuration parent not protected")
    return ident


def cluster_dropin_snapshot(backend,state):
    """Bind only the product's signed additional PostgreSQL config."""
    directory=host.PGCONF/"conf.d"
    expected=state["pgconf_identity"]
    if not host.same_identity(host.PGCONF,expected):
        raise tx.RecoveryRequired("purge cluster configuration identity differs")
    ident=host.identity(directory)
    if (directory.is_symlink() or not directory.is_dir() or ident["uid"]!=expected["uid"]
            or ident["mode"] & 0o022 or {p.name for p in directory.iterdir()}!={"datarelay-control.conf"}):
        raise tx.RecoveryRequired("purge cluster drop-in inventory differs")
    path=directory/"datarelay-control.conf"
    file=host.identity(path)
    if (file["uid"]!=expected["uid"] or file["mode"]!=0o644):
        raise tx.RecoveryRequired("purge cluster drop-in ownership differs")
    source=backend.payload/"release/packaging/native/postgres/drcontrol.conf"
    digest=host.packages.digest(source)
    fd=os.open(directory,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        if upgrade.file_identity(os.fstat(fd))!=ident:
            raise tx.RecoveryRequired("purge cluster drop-in directory changed")
        upgrade.read_owned_at(fd,path.name,file,digest,limit=262144)
    finally:
        os.close(fd)
    return {"directory":ident,"file":file,"sha256":digest}


def remove_cluster_dropin_residue(binding):
    """pg_dropcluster may leave our added file and its nonempty parents.

    Only after the admitted cluster drop command succeeds, check data
    absence and the exact residual inventory. No recursive removal.
    All names are fixed and directory descriptors are pinned.
    """
    if host.exists(host.PGDATA):
        raise tx.RecoveryRequired("purge cluster data remains")
    if not host.exists(host.PGCONF):
        return
    if not host.same_identity(host.PGCONF,binding["pgconf_identity"]):
        raise tx.RecoveryRequired("purge cluster residual identity differs")
    host.require_unmounted_tree(host.PGCONF)
    parent=host.PGCONF.parent
    parent_ident=cluster_config_parent(binding["pgconf_identity"])
    if parent_ident!=binding["pgconf_parent_identity"]:
        raise tx.RecoveryRequired("purge cluster residual parent changed")
    pfd=os.open(parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        if upgrade.file_identity(os.fstat(pfd))!=parent_ident:
            raise tx.RecoveryRequired("purge cluster residual parent changed")
        fd=os.open(host.PGCONF.name,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=pfd)
        try:
            if upgrade.file_identity(os.fstat(fd))!=binding["pgconf_identity"]:
                raise tx.RecoveryRequired("purge cluster residual directory changed")
            names=set(os.listdir(fd))
            if names-{"conf.d"}:
                raise tx.RecoveryRequired("purge cluster foreign residual configuration")
            if names:
                dfd=os.open("conf.d",os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW,dir_fd=fd)
                try:
                    item=binding["dropin"]
                    if upgrade.file_identity(os.fstat(dfd))!=item["directory"]:
                        raise tx.RecoveryRequired("purge cluster residual drop-in directory changed")
                    files=set(os.listdir(dfd))
                    if files-{"datarelay-control.conf"}:
                        raise tx.RecoveryRequired("purge cluster foreign residual drop-in")
                    if files:
                        upgrade.read_owned_at(dfd,"datarelay-control.conf",item["file"],item["sha256"],limit=262144)
                        os.unlink("datarelay-control.conf",dir_fd=dfd)
                        os.fsync(dfd)
                finally:
                    os.close(dfd)
                os.rmdir("conf.d",dir_fd=fd)
                os.fsync(fd)
        finally:
            os.close(fd)
        os.rmdir(host.PGCONF.name,dir_fd=pfd)
        os.fsync(pfd)
    finally:
        os.close(pfd)


def cluster_snapshot(backend,state):
    if state.get("cluster")!="BOOTSTRAPPED":
        raise tx.RecoveryRequired("purge dedicated cluster not owned")
    for path,key in ((host.PGDATA,"pgdata_identity"),(host.PGCONF,"pgconf_identity")):
        if not host.same_identity(path,state[key]) or any(p.is_symlink() for p in path.parents):
            raise tx.RecoveryRequired("purge cluster path identity differs")
        host.require_unmounted_tree(path)
        # pg_dropcluster also handles the canonical cluster log symlink.
        # Any other symlink (WAL or tablespace included) is unqualified.
        for entry in path.rglob("*"):
            if entry.is_symlink() and not (entry==host.PGCONF/"log" and
                    os.readlink(entry)=="/var/log/postgresql/postgresql-16-drcontrol.log"):
                raise tx.RecoveryRequired("purge cluster contains external path")
    rows=backend.cluster_state()
    port=backend.plan["pg_port"]
    if (len(rows)!=1 or int(rows[0]["port"])!=port or rows[0].get("pgdata")!=str(host.PGDATA)
            or rows[0].get("running") is not True):
        raise tx.RecoveryRequired("purge dedicated cluster not exactly active")
    endpoint=dict(socket_dir=Path("/run/postgresql"),port=port,administrator="postgres")
    db=host.database.dedicated_restore_identity(data_directory=host.PGDATA,**endpoint)
    inventory=json.loads(host.database.admin_query(**endpoint,sql="""SELECT json_build_object(
      'databases',(SELECT array_agg(datname ORDER BY datname) FROM pg_database),
      'roles',(SELECT array_agg(rolname ORDER BY rolname) FROM pg_roles WHERE rolname !~ '^pg_'),
      'tablespaces',(SELECT array_agg(spcname ORDER BY spcname) FROM pg_tablespace),
      'clients',(SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend' AND pid<>pg_backend_pid()),
      'prepared',(SELECT count(*) FROM pg_prepared_xacts),
      'data_directory',current_setting('data_directory'),'config_file',current_setting('config_file'),
      'hba_file',current_setting('hba_file'),
      'system_identifier',(SELECT system_identifier::text FROM pg_control_system()));"""))
    expected={"databases":["datarelay_control","postgres","template0","template1"],
              "roles":["datarelay_control","postgres"],"tablespaces":["pg_default","pg_global"],
              "clients":0,"prepared":0,"data_directory":str(host.PGDATA),
              "config_file":str(host.PGCONF/"postgresql.conf"),"hba_file":str(host.PGCONF/"pg_hba.conf"),
              "system_identifier":db["system_identifier"]}
    if db["sessions"]!=0 or inventory!=expected:
        raise tx.RecoveryRequired("purge cluster contains additional resources or active clients")
    return {"database":db,"inventory":inventory,"pgdata_identity":state["pgdata_identity"],
            "pgconf_identity":state["pgconf_identity"],
            "pgconf_parent_identity":cluster_config_parent(state["pgconf_identity"]),
            "dropin":cluster_dropin_snapshot(backend,state)}


def external_handoff(url):
    parsed=urlsplit(host.database.validate_url(url))
    database=unquote(parsed.path[1:])
    role=unquote(parsed.username)
    if not database or database in ("postgres","template0","template1") or not role or any(ord(c)<32 for c in database+role):
        raise ValueError("invalid external database handoff")
    # Never execute this SQL. The DBA must independently verify ownership,
    # scope and dependencies, and connect to an appropriate maintenance DB.
    quoted='"'+database.replace('"','""')+'"'
    return {"host":parsed.hostname,"port":parsed.port or 5432,"database":database,
            "role":role,"dba_only":True,"sql_for_review":"DROP DATABASE "+quoted+";",
            "role_removal":"DBA must independently verify all role dependencies; no DROP ROLE is generated."}


class Purge:
    def __init__(self,backend):
        self.backend=backend

    def _context(self,evidence):
        backend=self.backend
        row=backend._uninstall_receipt(evidence)
        if row["phase"]!="COMPLETE":
            raise tx.RecoveryRequired("purge requires completed keep-data uninstall")
        # COMPLETE branch revalidates all original removal postconditions,
        # with no stop/reload/removal effects.
        backend._continue_uninstall(evidence,row,initial=False)
        moved=evidence/"retained-root"
        state=tx.read_json(moved/".install-host.json")
        return row,state

    def _plan(self,evidence,row,state):
        backend=self.backend
        uid,gid=state["service_uid"],state["service_gid"]
        expected={"user":{"uid":uid,"gid":gid,"home":str(host.STATE),"shell":"/usr/sbin/nologin"},"group":gid}
        if (state["account"]!="CREATED" or uid<=0 or gid<=0 or account_state()!=expected):
            raise tx.RecoveryRequired("purge original account identity differs")
        require_idle_account(uid,gid)
        uids={os.geteuid(),uid}
        gids={os.getegid(),gid}
        directories=[]
        for path in (host.ETC,host.STATE,host.recorded_log_path(state),host.RUNTIME):
            if not host.exists(path):
                if path==host.RUNTIME:
                    continue
                raise tx.RecoveryRequired("purge retained directory missing")
            if path==host.RUNTIME:
                # tmpfiles-created volatile directory has no install inode.
                # Admit only canonical owner, mode and top-level names.
                ident=host.identity(path)
                if (ident["uid"],ident["gid"],ident["mode"])!=(uid,gid,0o750) or (
                        {child.name for child in path.iterdir()}-{"locks","runtime","tmp"}):
                    raise tx.RecoveryRequired("purge runtime directory differs")
            else:
                item=state["directories"].get(str(path),{})
                if item.get("status")!="CREATED" or not host.same_identity(path,item["identity"]):
                    raise tx.RecoveryRequired("purge retained directory identity differs")
                ident=item["identity"]
                for name,child in state["directories"].items():
                    target=Path(name)
                    if path in target.parents and (child.get("status")!="CREATED" or
                            not host.same_identity(target,child["identity"])):
                        raise tx.RecoveryRequired("purge retained subdirectory identity differs")
            parent=tx.protected_dir(path.parent)
            quarantine=parent/("."+path.name+"-purge")
            if host.exists(quarantine):
                raise tx.RecoveryRequired("purge quarantine already exists")
            directories.append({"path":str(path),"identity":ident,"parent_identity":host.identity(parent),
                                "snapshot":tree_snapshot(path,uids,gids)})
        cluster=cluster_snapshot(backend,state) if backend.dedicated else None
        handoff=None
        if not backend.dedicated:
            config=row["plan"].get("retained_config",{})
            if (not host.same_identity(backend.config,config.get("identity"))
                    or host.packages.digest(backend.config)!=config.get("sha256")):
                raise tx.RecoveryRequired("purge retained configuration identity differs")
            values=host.database.read_config(backend.payload/"release",backend.config)
            if values["DATABASE_URL"]!=backend.database_url:
                raise tx.RecoveryRequired("purge external database endpoint differs")
            handoff=external_handoff(backend.database_url)
        default=None
        if state.get("default_site")=="REMOVED":
            if state.get("nginx_existed") is not False or host.exists(host.NGINX_DEFAULT):
                raise tx.RecoveryRequired("purge nginx default site changed")
            target=Path(host.NGINX_DEFAULT_TARGET)
            parent=tx.protected_dir(host.NGINX_DEFAULT.parent)
            info,sha=host.services.checked_file(target)
            default={"parent_identity":host.identity(parent),"target_identity":upgrade.file_identity(info),"target_sha256":sha}
        plan={"schema_version":1,"operation":"purge_plan","status":"PLANNED","hostname":socket.gethostname(),
              "original":row["plan"]["original"],"uninstall_receipt_sha256":upgrade.digest(row),
              "mode":backend.plan["mode"],"account":expected,"directories":directories,
              "cluster":cluster,"external_dba":handoff,"nginx_default":default,"keep_os_packages":True,
              "keep_uninstall_evidence":True,"requires_exclusive_writers":True}
        return {**plan,"purge_plan_sha256":upgrade.digest(plan)}

    def plan(self):
        self._verify_bundle()
        evidence=host.protected_uninstall_evidence(host.ROOT)
        with tx.exclusive(evidence):
            if host.exists(evidence/RECEIPT):
                raise tx.RecoveryRequired("purge already recorded")
            row,state=self._context(evidence)
            return self._plan(evidence,row,state)

    def _verify_bundle(self):
        tx.protected_dir(self.backend.payload)
        host.prepare.verifier.verify_inventory(self.backend.payload)

    def execute(self,*,expected_plan_sha256,confirm_purge,writers_quiesced):
        if confirm_purge!=socket.gethostname() or writers_quiesced is not True:
            raise ValueError("exact hostname and exclusive writers required")
        self._verify_bundle()
        evidence=host.protected_uninstall_evidence(host.ROOT)
        with tx.exclusive(evidence):
            if host.exists(evidence/RECEIPT):
                raise tx.RecoveryRequired("purge already recorded")
            uninstall,state=self._context(evidence)
            plan=self._plan(evidence,uninstall,state)
            if plan["purge_plan_sha256"]!=expected_plan_sha256:
                raise tx.RecoveryRequired("approved purge plan changed")
            row={"schema_version":1,"plan":plan,"completed":[],"intent":None,"verified":False}
            tx.atomic_json(evidence/RECEIPT,row,replace=False)
            return self._run(evidence,row,state)

    def _receipt(self,evidence,uninstall):
        row=tx.read_json(evidence/RECEIPT)
        plan=row["plan"]
        if (set(row)!={"schema_version","plan","completed","intent","verified"} or row["schema_version"]!=1
                or type(row["verified"]) is not bool
                or plan["uninstall_receipt_sha256"]!=upgrade.digest(uninstall)
                or plan["hostname"]!=socket.gethostname()
                or plan["original"]!=uninstall["plan"]["original"]
                or plan["mode"]!=self.backend.plan["mode"]
                or upgrade.digest({k:v for k,v in plan.items() if k!="purge_plan_sha256"})!=plan["purge_plan_sha256"]):
            raise tx.RecoveryRequired("purge receipt binding differs")
        steps=self._steps(plan)
        if (row["completed"]!=steps[:len(row["completed"])] or
                row["verified"] and (row["completed"]!=steps or row["intent"] is not None) or
                row["intent"] is not None and (len(row["completed"])==len(steps)
                    or row["intent"]!=steps[len(row["completed"])])):
            raise tx.RecoveryRequired("purge progress binding differs")
        return row

    def status(self):
        self._verify_bundle()
        evidence=host.protected_uninstall_evidence(host.ROOT)
        with tx.exclusive(evidence):
            uninstall,_=self._context(evidence)
            row=self._receipt(evidence,uninstall)
            return self._result(row)

    def reconcile(self,*,expected_receipt_sha256,confirm_purge,writers_quiesced):
        if confirm_purge!=socket.gethostname() or writers_quiesced is not True:
            raise ValueError("exact hostname and exclusive writers required")
        self._verify_bundle()
        evidence=host.protected_uninstall_evidence(host.ROOT)
        with tx.exclusive(evidence):
            uninstall,state=self._context(evidence)
            row=self._receipt(evidence,uninstall)
            if upgrade.digest(row)!=expected_receipt_sha256:
                raise tx.RecoveryRequired("purge receipt changed")
            return self._run(evidence,row,state)

    def archive_completed(self,*,expected_receipt_sha256,confirm):
        """Retire a verified purge gate without deleting any lifecycle evidence.

        The destination is a content-addressed protected sibling. Fresh
        installation still independently admits all normal host resources.
        """
        if confirm!="ARCHIVE" or not tx.DIGEST.fullmatch(expected_receipt_sha256):
            raise ValueError("explicit archive confirmation and exact receipt required")
        self._verify_bundle()
        evidence=host.protected_uninstall_evidence(host.ROOT)
        with tx.exclusive(evidence):
            uninstall,state=self._context(evidence)
            row=self._receipt(evidence,uninstall)
            if upgrade.digest(row)!=expected_receipt_sha256 or not row["verified"]:
                raise tx.RecoveryRequired("completed purge receipt required")
            # A verified complete receipt makes _run a postcondition-only
            # check, with zero effect callbacks or new journal writes.
            if row["completed"]!=self._steps(row["plan"]) or row["intent"] is not None:
                raise tx.RecoveryRequired("purge progress is not terminal")
            result=self._run(evidence,row,state)
            if result["status"]!="PURGED" or result["receipt_sha256"]!=expected_receipt_sha256:
                raise tx.RecoveryRequired("purge postconditions differ")
            if {p.name for p in evidence.iterdir()}!={".install.lock","receipt.json",RECEIPT,"retained-root"}:
                raise tx.RecoveryRequired("purge evidence contains unknown entries")
            host.require_unmounted_tree(evidence)
            parent=tx.protected_dir(evidence.parent)
            if not host.same_identity(parent,uninstall["plan"]["root_parent_identity"]):
                raise tx.RecoveryRequired("purge evidence parent differs")
            ident=host.identity(evidence)
            archive=parent/(evidence.name+"-purged-"+expected_receipt_sha256)
            tx.rename_noreplace(evidence,archive)
            tx.sync_dir(parent)
            if (host.exists(evidence) or not host.same_identity(archive,ident)
                    or stat.S_IMODE(archive.stat().st_mode)!=0o700
                    or upgrade.digest(tx.read_json(archive/RECEIPT))!=expected_receipt_sha256
                    or tx.read_json(archive/"receipt.json")!=uninstall):
                raise tx.RecoveryRequired("purge archive publication differs")
            return {"status":"EVIDENCE_ARCHIVED","archive":str(archive),
                    "receipt_sha256":expected_receipt_sha256,"fresh_install_requires_admission":True,
                    "external_database_retained":result["external_database_retained"]}

    @staticmethod
    def _steps(plan):
        return (["cluster"] if plan["cluster"] is not None else [])+[
            "directory:"+item["path"] for item in plan["directories"]]+["user","group"]+(
            ["nginx-default"] if plan["nginx_default"] is not None else [])

    def _result(self,row):
        complete=row["verified"] and row["completed"]==self._steps(row["plan"])
        return {"status":"PURGED" if complete else "RECOVERY_REQUIRED","historical":True,
                "receipt_sha256":upgrade.digest(row),"completed":row["completed"],"intent":row["intent"],
                "external_dba":row["plan"]["external_dba"],
                "external_database_retained":row["plan"]["external_dba"] is not None,
                "os_packages_retained":True}

    def _run(self,evidence,row,state):
        plan=row["plan"]
        backend=self.backend
        uid=plan["account"]["user"]["uid"]
        gid=plan["account"]["group"]
        uids={os.geteuid(),uid}
        gids={os.getegid(),gid}
        log_path=host.recorded_log_path(state)
        directory_steps={"directory:"+item["path"]:item for item in plan["directories"]}
        def purge_stage(step):
            if step in directory_steps:
                return "purge.directory"
            return "purge."+step
        def directory_paths(item):
            path=Path(item["path"])
            if path not in (host.ETC,host.STATE,log_path,host.RUNTIME):
                raise tx.RecoveryRequired("purge directory outside canonical scope")
            parent=tx.protected_dir(path.parent)
            if not host.same_identity(parent,item["parent_identity"]):
                raise tx.RecoveryRequired("purge directory parent differs")
            return path,parent/("."+path.name+"-purge")
        def default_verified():
            item=plan["nginx_default"]
            if not host.same_identity(host.NGINX_DEFAULT.parent,item["parent_identity"]):
                raise tx.RecoveryRequired("purge nginx default parent differs")
            info,sha=host.services.checked_file(Path(host.NGINX_DEFAULT_TARGET))
            if upgrade.file_identity(info)!=item["target_identity"] or sha!=item["target_sha256"]:
                raise tx.RecoveryRequired("purge nginx default target differs")
            if not host.exists(host.NGINX_DEFAULT):
                return False
            if not host.NGINX_DEFAULT.is_symlink() or os.readlink(host.NGINX_DEFAULT)!=host.NGINX_DEFAULT_TARGET:
                raise tx.RecoveryRequired("purge nginx default replacement differs")
            return True
        def done(step):
            if step=="cluster":
                return not backend.cluster_state() and not any(host.exists(p) for p in (host.PGDATA,host.PGCONF))
            if step in directory_steps:
                path,quarantine=directory_paths(directory_steps[step])
                return not host.exists(path) and not host.exists(quarantine)
            if step=="user": return account_state()["user"] is None
            if step=="group": return account_state()["group"] is None
            return default_verified()
        def apply(step):
            if step=="cluster":
                if cluster_snapshot(backend,state)!=plan["cluster"]:
                    raise tx.RecoveryRequired("purge cluster changed")
                backend.checked("/usr/bin/pg_dropcluster","--stop","16","drcontrol",timeout=180)
                remove_cluster_dropin_residue(plan["cluster"])
            elif step in directory_steps:
                item=directory_steps[step]
                path,quarantine=directory_paths(item)
                if (host.exists(quarantine) or not host.same_identity(path,item["identity"])
                        or tree_snapshot(path,uids,gids)!=item["snapshot"]):
                    raise tx.RecoveryRequired("purge retained tree changed")
                if not shutil.rmtree.avoids_symlink_attacks:
                    raise tx.RecoveryRequired("safe purge removal unavailable")
                tx.rename_noreplace(path,quarantine)
                tx.sync_dir(path.parent)
                if (not host.same_identity(quarantine,item["identity"])
                        or tree_snapshot(quarantine,uids,gids)!=item["snapshot"]):
                    raise tx.RecoveryRequired("purge quarantined tree changed")
                fd=os.open(path.parent,os.O_DIRECTORY|os.O_NOFOLLOW)
                try:
                    if upgrade.file_identity(os.fstat(fd))!=item["parent_identity"]:
                        raise tx.RecoveryRequired("purge parent identity changed")
                    shutil.rmtree(quarantine.name,dir_fd=fd)
                    os.fsync(fd)
                finally:
                    os.close(fd)
            elif step=="user":
                if account_state()!=plan["account"]:
                    raise tx.RecoveryRequired("purge account changed")
                backend.checked("/usr/sbin/userdel",host.ACCOUNT)
            elif step=="group":
                current=account_state()
                if current["user"] is not None or current["group"]!=gid:
                    raise tx.RecoveryRequired("purge group changed")
                backend.checked("/usr/sbin/groupdel",host.ACCOUNT)
            else:
                if default_verified():
                    raise tx.RecoveryRequired("purge default site already present")
                host.NGINX_DEFAULT.symlink_to(host.NGINX_DEFAULT_TARGET)
                tx.sync_dir(host.NGINX_DEFAULT.parent)
        def reload_default():
            if not host.nginx.config_valid(host.command("/usr/sbin/nginx","-t")):
                raise tx.RecoveryRequired("purge nginx default configuration invalid")
            backend.checked("/usr/bin/systemctl","reload","nginx",timeout=120)
            if backend.checked("/usr/bin/systemctl","is-active","nginx")!="active":
                raise tx.RecoveryRequired("purge nginx reload not verified")
        # Before new destructive effects, re-admit all still untouched data
        # trees and the remaining identity. Pending partial effects stay frozen.
        if row["intent"] is None:
            for step,item in directory_steps.items():
                if step not in row["completed"]:
                    path,quarantine=directory_paths(item)
                    if (host.exists(quarantine) or not host.same_identity(path,item["identity"])
                            or tree_snapshot(path,uids,gids)!=item["snapshot"]):
                        raise tx.RecoveryRequired("purge retained tree changed")
            if "user" not in row["completed"] and account_state()!=plan["account"]:
                raise tx.RecoveryRequired("purge account changed")
        for step in row["completed"]:
            if not done(step):
                raise tx.RecoveryRequired("purge completed resource reappeared")
        for step in self._steps(plan)[len(row["completed"]):]:
            if host.exists(host.ROOT) or not backend.units.uninstall_unloaded():
                raise tx.RecoveryRequired("purge installed runtime reappeared")
            require_idle_account(uid,gid)
            prior=row["intent"]==step
            if prior:
                # Irreversible commands and partial tree removals are never
                # replayed. Only independently complete absence can advance.
                if not done(step):
                    raise tx.RecoveryRequired("purge uncertain effect requires operator reconciliation")
            else:
                absent=done(step)
                # userdel may also remove the dedicated private group.
                if absent and not (step=="group" and "user" in row["completed"]):
                    raise tx.RecoveryRequired("purge target absent before intent")
                row["intent"]=step
                tx.atomic_json(evidence/RECEIPT,row)
                if not absent:
                    try:
                        apply(step)
                    except Exception as exc:
                        tx.report_failure(purge_stage(step),exc)
                        raise
            try:
                if not done(step):
                    raise tx.RecoveryRequired("purge effect not verified")
            except Exception as exc:
                tx.report_failure(purge_stage(step),exc)
                raise
            if step=="nginx-default":
                reload_default()
            row["completed"].append(step)
            row["intent"]=None
            tx.atomic_json(evidence/RECEIPT,row)
        if (any(not done(step) for step in self._steps(plan)) or
                any(host.exists(path) for path in (host.ROOT,host.ETC,host.STATE,log_path,host.RUNTIME))
                or not backend.units.uninstall_unloaded()):
            raise tx.RecoveryRequired("purge final resource absence differs")
        if not row["verified"]:
            row["verified"]=True
            tx.atomic_json(evidence/RECEIPT,row)
        return self._result(row)
