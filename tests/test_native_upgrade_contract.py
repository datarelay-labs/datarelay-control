"""Native upgrade preparation and immutable readiness contract."""
from pathlib import Path
import hashlib
import json
import shutil
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts/native-install/lib"))
import install_upgrade as upgrade
import install_transaction as tx
import install_host as host
import install_database as db
import install_service as svc

SOURCE = {"version":"1.9.0","artifact_sha256":"a"*64,"mode":"external","plan_sha256":"b"*64}
CANDIDATE = {"version":"1.10.0","artifact_sha256":"c"*64}
ORIGINAL = (b"# preserved operator comment\nDATABASE_URL=postgresql://app:fixture-password@127.0.0.1:5432/fixture\n"
            b"SECRET_KEY=fixture-secret\nJWT_SECRET_KEY=fixture-jwt\nENCRYPTION_KEY=fixture-encryption\n"
            b"GDC_PROXY_RELOAD_TOKEN=fixture-reload\nGDC_HTTP_PORT=19080\n"
            b"CUSTOM_OPERATOR_SETTING=unchanged\n")
ENV_TEMPLATE = "packaging/native/env/datarelay-control.env.template"


def candidate_tree(path):
    path.mkdir(parents=True)
    for item in ("scripts/release/bootstrap_env_secrets.py",):
        dest=path/item
        dest.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(ROOT/item,dest)
    shutil.copytree(ROOT/"packaging/native",path/"packaging/native")
    return path


@pytest.mark.parametrize("before,after,expected",[
    ("1.9.0","1.10.0",True),("1.0.0","1.0.0",False),("2.0.0","1.99.9",False)])
def test_numeric_version_order(before,after,expected):
    assert upgrade.version_order(before,after) is expected
    with pytest.raises(ValueError):
        upgrade.version_order(before,"v2.0.0")


@pytest.mark.parametrize("case",["legacy","existing-salt","changed-default","forbidden-default",
                                 "missing-secret","ambiguous-default","no-change"])
def test_configuration_transition_adds_only_missing_signed_defaults(tmp_path,case):
    source=candidate_tree(tmp_path/"source")
    candidate=candidate_tree(tmp_path/"candidate")
    original=ORIGINAL
    template=candidate/ENV_TEMPLATE
    if case=="existing-salt":
        original+=b"GDC_PROTECTION_HASH_SALT=existing-salt\n"
    elif case=="changed-default":
        template.write_text(template.read_text().replace("GDC_HTTP_PORT=18080","GDC_HTTP_PORT=9999"))
    elif case=="forbidden-default":
        template.write_text(template.read_text()+"ENCRYPTION_KEY=other\n")
    elif case=="missing-secret":
        original=original.replace(b"ENCRYPTION_KEY=fixture-encryption\n",b"")
    elif case=="ambiguous-default":
        template.write_text(template.read_text()+'NEW_SETTING="two words"\n')
    elif case=="no-change":
        original+=b"GDC_PROTECTION_HASH_SALT=existing-salt\n"
        template.write_text("GDC_HTTP_PORT=18080\n")
    if case in ("forbidden-default","missing-secret","ambiguous-default"):
        with pytest.raises(tx.RecoveryRequired):
            upgrade.config_transition(source,candidate,original)
        return
    body,receipt=upgrade.config_transition(source,candidate,original)
    assert body.startswith(original)
    assert receipt["before_sha256"]==hashlib.sha256(original).hexdigest()
    assert receipt["after_sha256"]==hashlib.sha256(body).hexdigest()
    assert "fixture-password" not in json.dumps(receipt)
    parsed=db.bootstrap_module(candidate).parse_native_env(body.decode())
    assert parsed["GDC_HTTP_PORT"]=="19080"
    assert parsed["CUSTOM_OPERATOR_SETTING"]=="unchanged"
    assert parsed["ENCRYPTION_KEY"]=="fixture-encryption"
    assert parsed["GDC_PROTECTION_HASH_SALT"]==("existing-salt" if case in ("existing-salt","no-change") else "change-me-protection-salt")
    if case=="no-change":
        assert body==original and receipt["added_keys"]==[]


def test_unit_transition_only_fingerprints_changed_canonical_files(tmp_path):
    source=candidate_tree(tmp_path/"source")
    candidate=candidate_tree(tmp_path/"candidate")
    assert upgrade.unit_transition(source,candidate,dedicated=True)==[]
    path=candidate/"packaging/native/systemd"/svc.API
    path.write_bytes(path.read_bytes()+b"\n# candidate change\n")
    result=upgrade.unit_transition(source,candidate,dedicated=True)
    assert len(result)==1 and result[0]["name"]==svc.API
    assert result[0]["before_sha256"]!=result[0]["after_sha256"]


def evidence():
    return {"identity":{"device":1,"inode":2,"uid":0,"gid":0,"mode":493},
            "tree_sha256":"d"*64,"revision":"old_revision","head":"new_revision",
            "configuration":{"before_sha256":"e"*64,"after_sha256":"f"*64,"added_keys":["NEW"]},
            "units":[],"package_actions":[]}


@pytest.mark.parametrize("case",["ok","tree","identity","config","units","packages","revision",
                                 "head","candidate","receipt","repeat","same-version"])
def test_prepared_receipt_binds_all_readiness_facts(tmp_path,case):
    with tx.exclusive(tmp_path) as root:
        if case=="same-version":
            with pytest.raises(ValueError):
                upgrade.begin(root,SOURCE,{"version":SOURCE["version"],"artifact_sha256":"c"*64})
            assert not (root/upgrade.RECEIPT).exists()
            return
        row=upgrade.begin(root,SOURCE,CANDIDATE)
        assert row["phase"]=="STAGING"
        inputs=evidence()
        row=upgrade.candidate_evidence(SOURCE,row,**inputs)
        upgrade.write(root,SOURCE,row)
        if case=="repeat":
            with pytest.raises(tx.RecoveryRequired,match="existing upgrade"):
                upgrade.begin(root,SOURCE,CANDIDATE)
            return
        target=CANDIDATE
        if case=="tree": inputs["tree_sha256"]="1"*64
        elif case=="identity": inputs["identity"]={**inputs["identity"],"inode":3}
        elif case=="config": inputs["configuration"]={**inputs["configuration"],"added_keys":[]}
        elif case=="units": inputs["units"]=[{"name":"unit"}]
        elif case=="packages": inputs["package_actions"]=[{"package":"x"}]
        elif case=="revision": inputs["revision"]="other"
        elif case=="head": inputs["head"]="other"
        elif case=="candidate": target={**target,"artifact_sha256":"1"*64}
        elif case=="receipt":
            tx.atomic_json(root/upgrade.RECEIPT,{**row,"candidate_head":"tampered"})
        if case=="ok":
            assert upgrade.verify_prepared(root,SOURCE,candidate=target,**inputs)==row
        else:
            with pytest.raises(tx.RecoveryRequired):
                upgrade.verify_prepared(root,SOURCE,candidate=target,**inputs)


@pytest.mark.parametrize("case",["success","same-version","failed-stage","source-drift","interrupted","existing","tampered"])
def test_host_upgrade_staging_never_changes_current_or_services(tmp_path,monkeypatch,case):
    from types import SimpleNamespace
    root=tmp_path/"install"
    root.mkdir()
    releases=root/"releases"
    releases.mkdir()
    old=candidate_tree(releases/SOURCE["version"])
    (root/"current").symlink_to("releases/"+SOURCE["version"])
    payload=tmp_path/"payload"
    payload.mkdir()
    workspace=tmp_path/"workspace"
    workspace.mkdir()
    h=object.__new__(host.FreshHost)
    h.payload=payload
    h.release=old
    h.config=tmp_path/"env"
    h.config.write_bytes(ORIGINAL)
    h.plan={"mode":"external"}
    h.doc=SOURCE
    h.dedicated=False
    h.units=SimpleNamespace(maintenance_snapshot=lambda:{svc.TARGET:"active"})
    h.verify_directory=lambda path:host.identity(path)
    checks=[]
    def source_record(_):
        checks.append(1)
        if case=="source-drift" and len(checks)>1:
            return {**SOURCE,"artifact_sha256":"e"*64}
        return SOURCE
    h._upgrade_source_record=source_record
    monkeypatch.setattr(host,"ROOT",root)
    monkeypatch.setattr(host.prepare.verifier,"verify_inventory",lambda path:None)
    def stage(path,*args,**kw):
        assert tx.read_json(root/upgrade.RECEIPT)["phase"]=="STAGING"
        assert tx.current_target(root)=="releases/"+SOURCE["version"]
        with pytest.raises(tx.RecoveryRequired,match="another lifecycle"):
            with tx.exclusive(root):
                pass
        if case=="failed-stage":
            raise RuntimeError("stage failed")
        if case=="interrupted":
            raise KeyboardInterrupt()
        candidate_tree(path)
        return {"canonical":{"signature_verified":True}}
    monkeypatch.setattr(host.prepare,"prepare_candidate",stage)
    monkeypatch.setattr(host.prepare,"sealed_tree_digest",lambda path:hashlib.sha256(
        (path/ENV_TEMPLATE).read_bytes()).hexdigest())
    def inputs(candidate,*args):
        return {**evidence(),"identity":host.identity(candidate),
                "tree_sha256":host.prepare.sealed_tree_digest(candidate)}
    h._upgrade_candidate_inputs=inputs
    doc=CANDIDATE if case!="same-version" else {"version":SOURCE["version"],"artifact_sha256":"c"*64}
    if case=="existing":
        (releases/CANDIDATE["version"]).mkdir()
    if case=="same-version":
        assert h.prepare_upgrade(payload,doc,{},workspace)["status"]=="VERSION_REFUSED"
        assert not (root/upgrade.RECEIPT).exists()
    elif case=="existing":
        with pytest.raises(tx.RecoveryRequired,match="already exists"):
            h.prepare_upgrade(payload,doc,{},workspace)
        assert not (root/upgrade.RECEIPT).exists()
    elif case in ("failed-stage","source-drift","interrupted"):
        with pytest.raises(KeyboardInterrupt if case=="interrupted" else RuntimeError):
            h.prepare_upgrade(payload,doc,{},workspace)
        row=tx.read_json(root/upgrade.RECEIPT)
        assert row["phase"]=="STAGING"
        assert row["status"]==("PREPARING" if case=="interrupted" else "RECOVERY_REQUIRED")
    else:
        row=h.prepare_upgrade(payload,doc,{},workspace)
        assert row["status"]=="PREPARED"
        if case=="tampered":
            candidate=releases/CANDIDATE["version"]
            template=candidate/ENV_TEMPLATE
            template.write_bytes(template.read_bytes()+b"# tampered\n")
            with pytest.raises(tx.RecoveryRequired,match="identity changed"):
                h.verify_upgrade_prepared(payload,doc,workspace)
        else:
            assert h.verify_upgrade_prepared(payload,doc,workspace)==row
    assert tx.current_target(root)=="releases/"+SOURCE["version"]
    assert h.config.read_bytes()==ORIGINAL


def test_retention_uses_committed_history_not_directory_names():
    entries=[{"version":f"1.{n}.0","artifact_sha256":str(n)*64} for n in (4,3,2,1)]
    assert upgrade.retained_releases(entries[0],entries)["keep"]==entries[:3]
    assert upgrade.retained_releases(entries[0],entries)["cleanup_candidates"]==entries[3:]
    with pytest.raises(tx.RecoveryRequired,match="conflicting"):
        upgrade.retained_releases(entries[0],[{**entries[0],"artifact_sha256":"a"*64}])


@pytest.mark.parametrize("case",["ok","wrong-version","wrong-revision","wrong-config","no-config","tampered","collision"])
def test_pre_upgrade_backup_receipt_binds_rollback_target(tmp_path,monkeypatch,case):
    import install_backup as backup
    # Use the actual native receipt verification/publication, with only
    # PostgreSQL TOC inspection substituted for this small byte fixture.
    folder=tmp_path/"backups"
    folder.mkdir(mode=0o700)
    journal=tmp_path/"journal"
    journal.mkdir()
    inputs=evidence()
    inputs["configuration"]["before_sha256"]=hashlib.sha256(ORIGINAL).hexdigest()
    prepared=upgrade.candidate_evidence(SOURCE,upgrade.begin(journal,SOURCE,CANDIDATE),**inputs)
    name="gdc-postgres-20261216T000000Z.dump"
    config_name=name.removesuffix(".dump")+".config.tar"
    monkeypatch.setattr(backup,"archive_list",lambda stream:b"1; 1259 100 TABLE public fixture fixture\n")
    with backup.private_directory(folder) as directory:
        data=b"PGDMPfixture"
        backup.put(directory,name,data)
        backup.put(directory,name+".sha256",f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode())
        backup.config_tar(directory,config_name,{
           "etc/datarelay-control/datarelay-control.env":ORIGINAL if case!="wrong-config" else b"DIFFERENT=1\n",
           "var/lib/datarelay-control/tls/server.crt":b"fixture-cert",
           "var/lib/datarelay-control/tls/server.key":b"fixture-key"})
        archived={"schema_version":1,"kind":"native_postgres_backup","version":SOURCE["version"],
                  "artifact_sha256":SOURCE["artifact_sha256"],"mode":SOURCE["mode"],
                  "revision":"old_revision","dump":backup.fingerprint(directory,name),
                  "config":None if case=="no-config" else backup.fingerprint(directory,config_name)}
        if case=="wrong-version": archived["version"]="1.8.0"
        if case=="wrong-revision": archived["revision"]="wrong"
        backup.put(directory,name+".native.json",(json.dumps(archived)+"\n").encode())
        if case in ("wrong-version","wrong-revision","wrong-config","no-config"):
            with pytest.raises(tx.RecoveryRequired):
                upgrade.publish_upgrade_backup(directory,prepared,archived)
            assert not list(folder.glob("upgrade-*.json"))
            return
        label,row=upgrade.publish_upgrade_backup(directory,prepared,archived)
        assert upgrade.verify_upgrade_backup(directory,label,prepared)==row
        if case=="tampered":
            (folder/label).write_text(json.dumps({**row,"candidate":SOURCE}))
            with pytest.raises(tx.RecoveryRequired):
                upgrade.verify_upgrade_backup(directory,label,prepared)
        elif case=="collision":
            original=(folder/label).read_bytes()
            with pytest.raises(FileExistsError):
                upgrade.publish_upgrade_backup(directory,prepared,archived)
            assert (folder/label).read_bytes()==original
        assert not list(folder.glob(".upgrade-receipt-*"))


def test_candidate_inputs_read_private_proposed_env_without_live_write(tmp_path,monkeypatch):
    root=tmp_path/"install"
    release=candidate_tree(root/"releases"/SOURCE["version"])
    candidate=candidate_tree(root/"releases"/CANDIDATE["version"])
    workspace=tmp_path/"workspace"
    workspace.mkdir()
    h=object.__new__(host.FreshHost)
    h.release=release
    h.config=tmp_path/"env"
    h.config.write_bytes(ORIGINAL)
    h.dedicated=False
    h.plan={"mode":"external"}
    h.backup_config_snapshot=lambda:{str(h.config).lstrip("/"):h.config.read_bytes()}
    monkeypatch.setattr(host,"ROOT",root)
    monkeypatch.setattr(db,"migration_check",lambda *a,**kw:{"repo_heads":["old_revision"]})
    def validate(path,config,revision):
        assert path==candidate and revision=="old_revision"
        assert config!=h.config and config.stat().st_mode&0o777==0o600
        values=db.read_config(candidate,config)
        assert values["GDC_HTTP_PORT"]=="19080"
        assert values["GDC_PROTECTION_HASH_SALT"]=="change-me-protection-salt"
        assert h.config.read_bytes()==ORIGINAL
        return "new_revision"
    monkeypatch.setattr(db,"pre_upgrade_existing",validate)
    monkeypatch.setattr(host.packages.planner,"plan",lambda *a,**kw:{"install_actions":[]})
    monkeypatch.setattr(host.prepare,"sealed_tree_digest",lambda p:"d"*64)
    monkeypatch.setattr(host,"verified_payload_digest",lambda path:"9"*64)
    result=h._upgrade_candidate_inputs(candidate,CANDIDATE,tmp_path,workspace)
    assert result["payload_sha256"]=="9"*64
    assert result["head"]=="new_revision" and result["revision"]=="old_revision"
    assert result["units"]==[] and result["package_actions"]==[]
    assert "fixture-password" not in json.dumps(result)
    assert not list(workspace.iterdir())
    assert h.config.read_bytes()==ORIGINAL


@pytest.mark.parametrize("case",["valid","symlink","changed","fifo"])
def test_config_snapshot_refuses_untrusted_tls_file(tmp_path,monkeypatch,case):
    state=tmp_path/"state"
    tls=state/"tls"
    tls.mkdir(parents=True)
    etc=tmp_path/"etc"
    etc.mkdir()
    h=object.__new__(host.FreshHost)
    h.config=etc/"datarelay-control.env"
    h.config.write_bytes(ORIGINAL)
    cert=tls/"server.crt"
    key=tls/"server.key"
    cert.write_bytes(b"certificate")
    key.write_bytes(b"key")
    recorded={"config_identity":host.identity(h.config),
              "config_sha256":hashlib.sha256(ORIGINAL).hexdigest()}
    for path,name in ((cert,"tls_server_crt"),(key,"tls_server_key")):
        recorded[name]={"identity":host.identity(path),"sha256":hashlib.sha256(path.read_bytes()).hexdigest()}
    h.read=lambda:recorded
    parents={path:host.identity(path) for path in (etc,tls)}
    h.verify_directory=lambda path:parents[path]
    monkeypatch.setattr(host,"STATE",state)
    if case=="symlink":
        key.rename(tls/"original")
        key.symlink_to(tls/"original")
    elif case=="changed":
        key.write_bytes(b"different")
    elif case=="fifo":
        import os
        key.rename(tls/"original")
        os.mkfifo(key)
    if case=="valid":
        assert h.backup_config_snapshot()[str(key).lstrip("/")]==b"key"
    else:
        with pytest.raises((OSError,tx.RecoveryRequired)):
            h.backup_config_snapshot()


BACKUP_REF={"name":"upgrade-1.9.0-to-1.10.0-20261216T000000Z.json","sha256":"a"*64}


def staged(root):
    row=upgrade.candidate_evidence(SOURCE,upgrade.begin(root,SOURCE,CANDIDATE),**evidence())
    upgrade.write(root,SOURCE,row)
    return row


def owned(path):
    return {"identity":upgrade.file_identity(path.lstat()),
            "sha256":hashlib.sha256(path.read_bytes()).hexdigest()}


@pytest.mark.parametrize("case",["success","before","after","foreign","identical-foreign","symlink","wrong-rollback"])
def test_owned_file_transition_and_rollback_preserve_exact_inode_evidence(tmp_path,case):
    path=tmp_path/"managed.env"
    original=b"OLD=value\n"
    new=b"OLD=value\nNEW=value\n"
    path.write_bytes(original)
    path.chmod(0o640)
    parent=upgrade.file_identity(tmp_path.lstat())
    before=owned(path)
    rows=[]
    def record(row):
        rows.append(row)
        assert row["before"]==before
        assert row["parent_identity"]==parent
        assert path.read_bytes()==(original if row["status"]=="PUBLISHING" else new)
        if (case=="before" and row["status"]=="PUBLISHING") or (case=="after" and row["status"]=="PUBLISHED"):
            raise KeyboardInterrupt()
        if case in ("foreign","identical-foreign","symlink") and row["status"]=="PUBLISHING":
            path.rename(tmp_path/"operator-preserved")
            if case=="symlink":
                path.symlink_to(tmp_path/"operator-preserved")
            else:
                path.write_bytes(original if case=="identical-foreign" else b"operator")
                path.chmod(0o640)
    args=dict(parent_identity=parent,before=before,after=new,record=record)
    if case in ("before","after"):
        with pytest.raises(KeyboardInterrupt):
            upgrade.replace_owned_file(path,**args)
    elif case in ("foreign","identical-foreign","symlink"):
        with pytest.raises((OSError,tx.RecoveryRequired)):
            upgrade.replace_owned_file(path,**args)
        with pytest.raises(tx.RecoveryRequired,match="unknown"):
            upgrade.inspect_file_transition(path,rows[0],parent_identity=parent)
        assert (tmp_path/"operator-preserved").read_bytes()==original
        assert path.read_bytes()==(b"operator" if case=="foreign" else original)
        return
    else:
        upgrade.replace_owned_file(path,**args)
    row=rows[0]
    assert upgrade.inspect_file_transition(path,row,parent_identity=parent)==("OLD" if case=="before" else "NEW")
    reversed_rows=[]
    if case=="wrong-rollback":
        with pytest.raises(tx.RecoveryRequired,match="rollback file bytes"):
            upgrade.revert_owned_file(path,row,b"foreign",record=reversed_rows.append)
        assert path.read_bytes()==new
        return
    restored=upgrade.revert_owned_file(path,row,original,record=reversed_rows.append)
    assert restored==owned(path)
    assert path.read_bytes()==original and path.stat().st_mode&0o777==0o640
    assert len(reversed_rows)==(0 if case=="before" else 2)
    assert not list(tmp_path.glob(".datarelay-transition-*"))


@pytest.mark.parametrize("case",["success","quiesce","capture","configure","units","switch","migration",
                                 "activate","verify","commit","rollback-failure","interrupt"])
def test_ordered_upgrade_engine_requires_backup_and_explicit_rollback_evidence(tmp_path,case):
    events=[]
    with tx.exclusive(tmp_path) as root:
        row=staged(root)
        def effect(name,phase):
            def run(execution):
                observed=upgrade.read(root,SOURCE)
                assert observed==execution.row
                assert observed["phase"]==phase
                assert upgrade.prepared_view(observed)==row
                events.append(name)
                if name not in ("quiesce","capture"):
                    assert observed["execution"]["backup_receipt"]==BACKUP_REF
                if case=="interrupt" and name=="migration":
                    raise KeyboardInterrupt()
                if name==case or (case=="rollback-failure" and name=="switch"):
                    raise RuntimeError("injected")
                if name=="capture": return BACKUP_REF
                if name=="commit":
                    return {"candidate":CANDIDATE,"head":row["candidate_head"],
                            "tree_sha256":row["candidate_tree_sha256"],
                            "configuration_sha256":row["configuration"]["after_sha256"],
                            "source":row["source"],"plan_sha256":row["plan_sha256"],
                            "backup_receipt":BACKUP_REF,"verified":True}
                return True
            return run
        def rollback(execution):
            assert execution.row["phase"]=="ROLLING_BACK"
            assert execution.row["execution"]["activation_possible"] is False
            assert execution.row["execution"]["migration_possible"] is (case=="migration")
            events.append("rollback")
            return case!="rollback-failure"
        args={name:effect(label,phase) for name,label,phase in (
              ("quiesce","quiesce","QUIESCING"),("capture","capture","BACKING_UP"),
              ("configure","configure","CONFIGURING"),("update_units","units","UPDATING_UNITS"),
              ("switch","switch","SWITCHING"),("migrate","migration","MIGRATING"),
              ("activate","activate","ACTIVATING"),("verify","verify","VERIFYING"),
              ("commit","commit","COMMITTING"))}
        if case=="interrupt":
            with pytest.raises(KeyboardInterrupt):
                upgrade.run_transition(root,SOURCE,row,rollback=rollback,**args)
            result=upgrade.read(root,SOURCE)
            assert result["phase"]=="MIGRATING" and result["execution"]["migration_possible"] is True
            assert result["status"]=="RUNNING"
            with pytest.raises(tx.RecoveryRequired,match="not prepared"):
                upgrade.run_transition(root,SOURCE,row,rollback=rollback,**args)
        else:
            code=upgrade.run_transition(root,SOURCE,row,rollback=rollback,**args)
            result=upgrade.read(root,SOURCE)
            if case=="success":
                assert code==0 and result["status"]=="COMMITTED"
                assert result["execution"]["active_sha256"]==upgrade.digest(result["execution"]["active"])
            elif case in ("activate","verify","commit","rollback-failure"):
                assert code==6 and result["status"]=="RECOVERY_REQUIRED"
                if case!="rollback-failure":
                    assert "rollback" not in events
            else:
                assert code==5 and result["status"]=="ROLLED_BACK"
                assert events[-1]=="rollback"
            with pytest.raises(tx.RecoveryRequired,match="not prepared"):
                upgrade.run_transition(root,SOURCE,row,rollback=rollback,**args)
        if case=="capture": assert "configure" not in events
        assert upgrade.prepared_view(result)==row


def test_upgrade_unit_transition_keeps_original_and_repair_receipts(tmp_path):
    root=tmp_path/"journal"
    systemd=tmp_path/"systemd"
    tmpfiles=tmp_path/"tmpfiles"
    for p in (root,systemd,tmpfiles): p.mkdir()
    source=candidate_tree(tmp_path/"source")
    candidate=candidate_tree(tmp_path/"candidate")
    assert svc.stage_files(source,root,dedicated=True,systemd=systemd,tmpfiles=tmpfiles)
    original=(root/".install-units.json").read_bytes()
    repair_row=tx.read_json(root/".install-units.json")["files"][0]
    victim=systemd/repair_row["name"]
    # Simulate a previously verified missing-file repair with a new inode.
    victim.rename(systemd/"preserved-inode")
    victim.write_bytes((systemd/"preserved-inode").read_bytes())
    victim.chmod(0o644)
    info,sha=svc.checked_file(victim)
    overlay={**repair_row,"device":info.st_dev,"inode":info.st_ino,"sha256":sha}
    for name in (svc.API,svc.SCHEDULER):
        path=candidate/"packaging/native/systemd"/name
        path.write_bytes(path.read_bytes()+b"\n# verified candidate\n")
    plan=upgrade.unit_transition(source,candidate,dedicated=True)
    with tx.exclusive(root):
        prepared=upgrade.candidate_evidence(SOURCE,upgrade.begin(root,SOURCE,CANDIDATE),**{**evidence(),"units":plan})
        upgrade.write(root,SOURCE,prepared)
        execution=upgrade.Execution.start(root,SOURCE,prepared)
        execution.advance("BACKING_UP")
        execution.advance("BACKED_UP",backup_receipt=BACKUP_REF)
        execution.advance("CONFIGURING")
        execution.advance("CONFIGURED")
        execution.advance("UPDATING_UNITS")
        assert svc.apply_upgrade_files(source,candidate,root,dedicated=True,replacements=[overlay],
            expected_changes=plan,record=execution.record_file,systemd=systemd,tmpfiles=tmpfiles)
        rows=execution.row["execution"]["files"]
        assert len(rows)==2
        assert rows[0]["before"]["identity"]["inode"]==overlay["inode"]
        for row in rows:
            name=row["key"].split(":",2)[2]
            path=systemd/name
            assert row["status"]=="PUBLISHED"
            assert upgrade.inspect_file_transition(path,row,parent_identity=row["parent_identity"])=="NEW"
            assert path.read_bytes()==(candidate/"packaging/native/systemd"/name).read_bytes()
        assert len(svc.verify_upgrade_files(source,candidate,root,dedicated=True,
                   replacements=[overlay],transitions=rows,systemd=systemd,tmpfiles=tmpfiles))==8
        with pytest.raises(tx.RecoveryRequired,match="inventory"):
            svc.verify_upgrade_files(source,candidate,root,dedicated=True,
                 replacements=[overlay],transitions=rows[:1],systemd=systemd,tmpfiles=tmpfiles)
        execution.save("ROLLING_BACK")
        for row in rows:
            name=row["key"].split(":",2)[2]
            path=systemd/name
            restored=upgrade.revert_owned_file(path,row,(source/"packaging/native/systemd"/name).read_bytes(),
                record=lambda item:execution.record_file({"key":"rollback:"+row["key"],**item}))
            assert restored==owned(path)
        assert (root/".install-units.json").read_bytes()==original
        assert len(execution.row["execution"]["files"])==4


@pytest.mark.parametrize("case",["success","not-stopped","source-drift","tampered-receipt","config-race"])
def test_host_quiesced_backup_and_environment_transition(tmp_path,monkeypatch,case):
    from types import SimpleNamespace
    import install_backup as backup
    root,state,etc=(tmp_path/name for name in ("install","state","etc"))
    for p in (root,state,etc): p.mkdir()
    folder=state/"backups"
    folder.mkdir(mode=0o700)
    env_dir=etc/"env.d"
    env_dir.mkdir(mode=0o750)
    source=candidate_tree(root/"releases"/SOURCE["version"])
    candidate=candidate_tree(root/"releases"/CANDIDATE["version"])
    h=object.__new__(host.FreshHost)
    h.doc=SOURCE
    h.plan={"mode":"external"}
    h.dedicated=False
    h.release=source
    h.config=etc/"datarelay-control.env"
    h.config.write_bytes(ORIGINAL)
    h.config.chmod(0o640)
    h.receipt=root/".install-host.json"
    h.units=SimpleNamespace(maintenance_stopped=lambda:case!="not-stopped")
    record={**SOURCE,"plan_sha256":host.plan_digest(h.plan)}
    # Canonical archive paths are fixed in production. Fixture uses the
    # same logical names while the real files live only under tmp_path.
    config_name="etc/datarelay-control/datarelay-control.env"
    files={config_name:ORIGINAL,"var/lib/datarelay-control/tls/server.crt":b"cert",
           "var/lib/datarelay-control/tls/server.key":b"key"}
    before=owned(h.config)
    h.save({"config_identity":before["identity"],"config_sha256":before["sha256"]})
    h.verify_directory=lambda path:host.identity(path)
    h.restore_static_admission=lambda:None
    h.backup_config_snapshot=lambda:{**files,str(h.config).lstrip("/"):h.config.read_bytes()}
    monkeypatch.setattr(host,"ROOT",root)
    monkeypatch.setattr(host,"STATE",state)
    monkeypatch.setattr(host,"ETC",etc)
    monkeypatch.setattr(host.prepare,"sealed_tree_digest",lambda p:"d"*64)
    monkeypatch.setattr(db,"migration_check",lambda *a,**kw:{"repo_heads":["old_revision"]})
    monkeypatch.setattr(backup,"require_no_other_sessions",lambda url:True)
    monkeypatch.setattr(backup,"archive_list",lambda stream:b"1; 1259 100 TABLE public fixture fixture\n")
    updated,plan=upgrade.config_transition(source,candidate,ORIGINAL)
    inputs={**evidence(),"identity":host.identity(candidate),"configuration":plan}
    name="gdc-postgres-20261216T000000Z.dump"
    config_archive=name.removesuffix(".dump")+".config.tar"
    def capture(*args,**kw):
        assert kw["revision"]=="old_revision"
        if case=="source-drift":
            h.config.write_bytes(b"operator update")
        assert kw["revalidate"]() is True
        with backup.private_directory(folder) as directory:
            data=b"PGDMPfixture"
            backup.put(directory,name,data)
            backup.put(directory,name+".sha256",f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode())
            backup.config_tar(directory,config_archive,files)
            archived={"schema_version":1,"kind":"native_postgres_backup","version":SOURCE["version"],
                      "artifact_sha256":SOURCE["artifact_sha256"],"mode":"external",
                      "revision":"old_revision","dump":backup.fingerprint(directory,name),
                      "config":backup.fingerprint(directory,config_archive)}
            backup.put(directory,name+".native.json",(json.dumps(archived)+"\n").encode())
        return archived
    monkeypatch.setattr(backup,"create_backup",capture)
    original_verify=h.upgrade_verified_backup
    def verified(execution):
        row,observed=original_verify(execution)
        return row,{**observed,str(h.config).lstrip("/"):observed[config_name]}
    h.upgrade_verified_backup=verified
    with tx.exclusive(root):
        prepared=upgrade.candidate_evidence(record,upgrade.begin(root,record,CANDIDATE),**inputs)
        upgrade.write(root,record,prepared)
        execution=upgrade.Execution.start(root,record,prepared)
        execution.advance("BACKING_UP")
        if case in ("not-stopped","source-drift"):
            with pytest.raises(tx.RecoveryRequired):
                h.upgrade_capture(execution)
            assert not list(folder.glob("upgrade-*.json"))
            assert h.config.read_bytes()==(ORIGINAL if case=="not-stopped" else b"operator update")
            return
        binding=h.upgrade_capture(execution)
        assert h.config.read_bytes()==ORIGINAL
        execution.advance("BACKED_UP",backup_receipt=binding)
        execution.advance("CONFIGURING")
        if case=="tampered-receipt":
            (folder/binding["name"]).write_text("{}")
        elif case=="config-race":
            h.config.write_bytes(b"operator update")
        if case in ("tampered-receipt","config-race"):
            with pytest.raises(tx.RecoveryRequired):
                h.upgrade_configure(execution)
            assert not list(env_dir.iterdir())
            return
        assert h.upgrade_configure(execution)
        assert h.config.read_bytes()==updated
        assert execution.row["execution"]["env_copy"]["status"]=="PUBLISHED"
        copy=env_dir/execution.row["execution"]["env_copy"]["name"]
        assert copy.read_bytes()==ORIGINAL and copy.stat().st_mode&0o777==0o600
        assert execution.row["execution"]["files"][0]["status"]=="PUBLISHED"
        assert h.read()["config_identity"]==before["identity"] # historical receipt unchanged


@pytest.mark.parametrize("case",["success","foreign","migration-possible","pointer-drift"])
def test_concrete_pre_migration_rollback_restores_exact_files(tmp_path,monkeypatch,case):
    from types import SimpleNamespace
    root,etc,systemd,tmpfiles=(tmp_path/n for n in ("install","etc","systemd","tmpfiles"))
    for p in (root,etc,systemd,tmpfiles): p.mkdir()
    old=candidate_tree(root/"releases"/SOURCE["version"])
    new=candidate_tree(root/"releases"/CANDIDATE["version"])
    (root/"current").symlink_to("releases/"+old.name)
    conf=etc/"datarelay-control.env"
    conf.write_bytes(ORIGINAL)
    conf.chmod(0o640)
    initial=owned(conf)
    updated,plan=upgrade.config_transition(old,new,ORIGINAL)
    candidate_unit=new/"packaging/native/systemd"/svc.API
    candidate_unit.write_bytes(candidate_unit.read_bytes()+b"\n# upgraded\n")
    svc.stage_files(old,root,dedicated=False,systemd=systemd,tmpfiles=tmpfiles)
    original_receipt=(root/".install-units.json").read_bytes()
    record={**SOURCE,"plan_sha256":host.plan_digest({"mode":"external"})}
    h=object.__new__(host.FreshHost)
    h.release,h.config,h.doc,h.plan,h.dedicated=old,conf,SOURCE,{"mode":"external"},False
    h.database_url=db.bootstrap_module(old).parse_native_env(ORIGINAL.decode())["DATABASE_URL"]
    h.receipt=root/".install-host.json"
    original_state={"release_identity":host.identity(old),"release_tree_sha256":"d"*64,
                    "config_identity":initial["identity"],"config_sha256":initial["sha256"]}
    h.save(original_state)
    monkeypatch.setattr(host,"ROOT",root)
    monkeypatch.setattr(host,"ETC",etc)
    monkeypatch.setattr(svc,"SYSTEMD",systemd)
    monkeypatch.setattr(svc,"TMPFILES_DIR",tmpfiles)
    monkeypatch.setattr(host.prepare,"sealed_tree_digest",lambda p:"d"*64)
    verify=svc.verify_published_files
    monkeypatch.setattr(svc,"verify_published_files",lambda *a,**kw:verify(*a,**{
        **kw,"systemd":systemd,"tmpfiles":tmpfiles}))
    monkeypatch.setattr(host.backup,"require_no_other_sessions",lambda url:True)
    monkeypatch.setattr(db,"migration_check",lambda *a,**kw:{"repo_heads":["old_revision"]})
    active=False
    def resume():
        nonlocal active
        active=True
        return True
    h.units=SimpleNamespace(target="releases/"+old.name,
        maintenance_snapshot=lambda **kw:{n:"inactive" for n in svc.UNITS},
        maintenance_stopped=lambda:not active,reload_upgrade_units=lambda:True,
        resume_after_restore=resume)
    h.verify_directory=lambda p:host.identity(p)
    h.upgrade_verified_backup=lambda execution:({}, {str(conf).lstrip("/"):ORIGINAL})
    h.reinstall_health=lambda:True
    def verify_original(**kw):
        evidence=kw["rollback_evidence"]
        assert evidence["configuration"]==owned(conf)
        assert conf.read_bytes()==ORIGINAL
        assert tx.current_target(root)==h.units.target
        verify(old,root,dedicated=False,replacements=evidence["units"],systemd=systemd,tmpfiles=tmpfiles)
        return [str(conf)]
    h.collect_install_evidence=verify_original
    changes=upgrade.unit_transition(old,new,dedicated=False)
    inputs={**evidence(),"configuration":plan,"units":changes,"identity":host.identity(new)}
    with tx.exclusive(root):
        prepared=upgrade.candidate_evidence(record,upgrade.begin(root,record,CANDIDATE),**inputs)
        upgrade.write(root,record,prepared)
        e=upgrade.Execution.start(root,record,prepared)
        e.advance("BACKING_UP")
        e.advance("BACKED_UP",backup_receipt=BACKUP_REF)
        e.advance("CONFIGURING")
        upgrade.replace_owned_file(conf,parent_identity=host.identity(etc),before=initial,after=updated,
            record=lambda row:e.record_file({"key":"configuration",**row}))
        e.advance("CONFIGURED")
        e.advance("UPDATING_UNITS")
        svc.apply_upgrade_files(old,new,root,dedicated=False,expected_changes=changes,
            record=e.record_file,systemd=systemd,tmpfiles=tmpfiles)
        e.advance("UNITS_UPDATED")
        e.advance("SWITCHING")
        tx.switch_current(root,expected=h.units.target,target="releases/"+new.name)
        e.advance("SWITCHED")
        if case=="migration-possible":
            e.advance("MIGRATING")
        elif case=="foreign":
            target=systemd/svc.API
            target.write_bytes(b"operator file")
        elif case=="pointer-drift":
            (root/"releases"/"9.0.0").mkdir()
            tx.switch_current(root,expected="releases/"+new.name,target="releases/9.0.0")
        e.save("ROLLING_BACK")
        if case=="migration-possible":
            assert h.upgrade_rollback_before_migration(e) is False
        elif case!="success":
            with pytest.raises(tx.RecoveryRequired):
                h.upgrade_rollback_before_migration(e)
        else:
            assert h.upgrade_rollback_before_migration(e)
            assert active and conf.read_bytes()==ORIGINAL
            assert tx.current_target(root)==h.units.target
            assert (systemd/svc.API).read_bytes()==(old/"packaging/native/systemd"/svc.API).read_bytes()
            assert e.row["execution"]["rollback_resources"]["configuration"]==owned(conf)
        if case!="success":
            assert not active and conf.read_bytes()==updated
        assert h.read()==original_state
        assert (root/".install-units.json").read_bytes()==original_receipt


@pytest.mark.parametrize("case",["success","package-change","unconfirmed","candidate-drift","migration-failure","activation-failure"])
def test_execute_prepared_upgrade_connects_ordered_host_adapters(tmp_path,monkeypatch,case):
    root=tmp_path/"install"
    root.mkdir()
    old=candidate_tree(root/"releases"/SOURCE["version"])
    new=candidate_tree(root/"releases"/CANDIDATE["version"])
    payload=tmp_path/"payload"
    payload.mkdir()
    h=object.__new__(host.FreshHost)
    h.payload,h.release,h.plan,h.doc=payload,old,{"mode":"external"},SOURCE
    record={**SOURCE,"plan_sha256":host.plan_digest(h.plan)}
    inputs={**evidence(),"identity":host.identity(new),"payload_sha256":"9"*64}
    monkeypatch.setattr(host,"verified_payload_digest",lambda path:"9"*64)
    if case=="package-change":
        inputs["package_actions"]=[{"package":"new"}]
    monkeypatch.setattr(host,"ROOT",root)
    monkeypatch.setattr(host.prepare.verifier,"verify_inventory",lambda p:None)
    monkeypatch.setattr(host.prepare,"sealed_tree_digest",lambda p:"d"*64)
    monkeypatch.setattr(host.packages.planner,"plan",lambda *a,**kw:{"install_actions":[]})
    h._upgrade_source_record=lambda root:record
    h._upgrade_candidate_inputs=lambda *args:inputs
    with tx.exclusive(root):
        prepared=upgrade.candidate_evidence(record,upgrade.begin(root,record,CANDIDATE),**inputs)
        upgrade.write(root,record,prepared)
    if case=="candidate-drift":
        monkeypatch.setattr(host.prepare,"sealed_tree_digest",lambda p:"e"*64)
    calls=[]
    def effect(name):
        def callback(execution):
            calls.append(name)
            assert upgrade.read(root,record)==execution.row
            if name=="capture": return BACKUP_REF
            if name=="migrate" and case=="migration-failure": return False
            if name=="activate" and case=="activation-failure": return False
            if name=="rollback": return False
            if name=="commit":
                row=execution.row
                return {"candidate":row["candidate"],"source":row["source"],"head":row["candidate_head"],
                        "tree_sha256":row["candidate_tree_sha256"],"configuration_sha256":row["configuration"]["after_sha256"],
                        "plan_sha256":row["plan_sha256"],"backup_receipt":row["execution"]["backup_receipt"],"verified":True}
            return True
        return callback
    for name in ("quiesce","capture","configure","update_units","switch","migrate","activate","verify","commit"):
        setattr(h,"upgrade_"+name,effect(name))
    h.upgrade_rollback_before_migration=effect("rollback")
    if case in ("package-change","unconfirmed","candidate-drift"):
        with pytest.raises((ValueError,tx.RecoveryRequired)):
            h.execute_prepared_upgrade(payload,CANDIDATE,tmp_path,confirm="" if case=="unconfirmed" else "UPGRADE",writers_quiesced=True)
        assert not calls and upgrade.read(root,record)==prepared
    else:
        code=h.execute_prepared_upgrade(payload,CANDIDATE,tmp_path,confirm="UPGRADE",writers_quiesced=True)
        assert code==(0 if case=="success" else 6)
        assert upgrade.read(root,record)["status"]==("COMMITTED" if case=="success" else "RECOVERY_REQUIRED")
        if case=="migration-failure":
            assert calls[-2:]==["migrate","rollback"]
        if case=="activation-failure":
            assert calls[-1]=="activate" and "rollback" not in calls


@pytest.mark.parametrize("case",[
    "committed","rollback","pending","wrong-candidate","missing-candidate",
    "package-drift","revision-drift","health-drift","capture-drift",
    "rollback-resource-drift","rollback-reverse-drift","rollback-uncertain",
    "payload-drift","legacy-unbound"])
@pytest.mark.parametrize("operation",["backup","reinstall"])
def test_backup_resolves_terminal_upgrade_authority(tmp_path,monkeypatch,case,operation):
    root=tmp_path/"install"
    old=candidate_tree(root/"releases"/SOURCE["version"])
    new=candidate_tree(root/"releases"/CANDIDATE["version"])
    state=tmp_path/"state"
    state.mkdir()
    (state/"backups").mkdir()
    payload=tmp_path/"payload"
    payload.mkdir()
    candidate_payload=tmp_path/"candidate-payload"
    candidate_payload.mkdir()
    conf=tmp_path/"config"
    conf.write_bytes(ORIGINAL)
    h=object.__new__(host.FreshHost)
    h.payload,h.release,h.plan,h.doc=payload,old,{"mode":"external"},SOURCE
    h.workspace=tmp_path
    h.config=conf
    record={**SOURCE,"plan_sha256":host.plan_digest(h.plan)}
    original_config={"identity":host.identity(conf),"sha256":hashlib.sha256(ORIGINAL).hexdigest()}
    original_state={"config_identity":original_config["identity"],"config_sha256":original_config["sha256"]}
    monkeypatch.setattr(host,"ROOT",root)
    monkeypatch.setattr(host,"STATE",state)
    monkeypatch.setattr(host,"_committed_install_record_locked",lambda *args,**kw:record)
    monkeypatch.setattr(host.prepare.verifier,"verify_inventory",lambda path:None)
    monkeypatch.setattr(host.prepare,"sealed_tree_digest",lambda p:"d"*64)
    monkeypatch.setattr(host.packages.planner,"plan",lambda *a,**kw:
                        {"install_actions":[{"package":"x"}] if case=="package-drift" else []})
    h.read=lambda:original_state
    h.verify_directory=lambda path:host.identity(path)
    h.reinstall_health=lambda:case!="health-drift"
    rollback=case.startswith("rollback")
    (candidate_payload/"SHA256SUMS").write_text("fixture-inventory")
    inputs={**evidence(),"identity":host.identity(new),
            "payload_sha256":host.packages.digest(candidate_payload/"SHA256SUMS"),
            "configuration":{"before_sha256":original_config["sha256"],
                "after_sha256":original_config["sha256"],"added_keys":[]}}
    if case=="legacy-unbound":
        inputs.pop("payload_sha256")
    with tx.exclusive(root):
        row=upgrade.candidate_evidence(record,upgrade.begin(root,record,CANDIDATE),**inputs)
        upgrade.write(root,record,row)
        tx.atomic_json(root/".install-units.json",{"files":[]})
        if case=="pending":
            upgrade.Execution.start(root,record,row)
        elif rollback:
            execution=upgrade.Execution.start(root,record,row)
            execution.save("ROLLING_BACK",rollback_resources={"configuration":original_config,"units":[]},
                migration_possible=case=="rollback-uncertain")
            if case=="rollback-resource-drift":
                execution.save(rollback_resources={"configuration":{**original_config,"sha256":"f"*64},"units":[]})
            if case=="rollback-reverse-drift":
                execution.save(files=[{"key":"rollback:configuration"}])
            execution.save(status="ROLLED_BACK",rollback_verified=True)
        else:
            def commit(e):
                row=e.row
                return {"candidate":row["candidate"],"source":row["source"],"head":row["candidate_head"],
                    "tree_sha256":row["candidate_tree_sha256"],"configuration_sha256":row["configuration"]["after_sha256"],
                    "plan_sha256":row["plan_sha256"],"backup_receipt":BACKUP_REF,"verified":True}
            ok=lambda e:True
            assert upgrade.run_transition(root,record,row,quiesce=ok,capture=lambda e:BACKUP_REF,
                configure=ok,update_units=ok,switch=ok,migrate=ok,activate=ok,verify=ok,commit=commit,rollback=ok)==0
    saved=(root/upgrade.RECEIPT).read_bytes()
    if case=="payload-drift":
        (candidate_payload/"SHA256SUMS").write_text("different-inventory")
    expected_release=old if rollback else new
    expected_revision=inputs["revision"] if rollback else inputs["head"]
    def migration(release,config,*,fresh):
        assert release==expected_release and config==conf and fresh is False
        return {"repo_heads":["wrong" if case=="revision-drift" else expected_revision]}
    monkeypatch.setattr(host.database,"migration_check",migration)
    monkeypatch.setattr(host.database,"read_config",lambda *a:{"DATABASE_URL":"postgresql://fixture@localhost/fixture"})
    checks=[]
    def collect(**kw):
        checks.append(kw)
        assert bool(kw["rollback_evidence"])==rollback
        assert bool(kw["transition"])!=rollback
        if case=="capture-drift" and len(checks)>1:
            raise tx.RecoveryRequired("configuration changed during capture")
    h.collect_install_evidence=collect
    def snapshot(*,evidence):
        assert evidence["config_identity"]==original_config["identity"]
        return {"fixture/config":ORIGINAL}
    h.backup_config_snapshot=snapshot
    calls=[]
    def capture(release,folder,**kw):
        calls.append(kw)
        assert release==expected_release and folder==state/"backups"
        with pytest.raises(tx.RecoveryRequired,match="another lifecycle"):
            with tx.exclusive(root):
                pass
        assert kw["revalidate"]()
        assert kw["version"]==(SOURCE if rollback else CANDIDATE)["version"]
        assert kw["artifact_sha256"]==(SOURCE if rollback else CANDIDATE)["artifact_sha256"]
        assert kw["revision"]==expected_revision
        assert kw["config_files"]=={"fixture/config":ORIGINAL}
        return {"version":kw["version"],"revision":kw["revision"]}
    monkeypatch.setattr(host.backup,"create_backup",capture)
    args={} if rollback or case=="missing-candidate" else {
        "candidate_payload":candidate_payload,"candidate_workspace":tmp_path,
        "candidate_doc":SOURCE if case=="wrong-candidate" else CANDIDATE}
    if operation=="reinstall":
        h.begin=lambda:pytest.fail("reinstall must not apply")
        result=h.reinstall_admission(**args)
        assert result["changed"] is False
        assert result["status"]==("ALREADY_INSTALLED" if case in ("committed","rollback","capture-drift") else "RECOVERY_REQUIRED")
        assert not calls
    elif case in ("committed","rollback"):
        assert h.backup_installed(with_config=True,**args)=={
            "version":(SOURCE if rollback else CANDIDATE)["version"],"revision":expected_revision}
        assert len(calls)==1 and len(checks)==2
    else:
        with pytest.raises(tx.RecoveryRequired):
            h.backup_installed(with_config=True,**args)
        assert len(calls)==(1 if case=="capture-drift" else 0)
    assert (root/upgrade.RECEIPT).read_bytes()==saved
    assert conf.read_bytes()==ORIGINAL


@pytest.mark.parametrize("case",["reversed","not-published","foreign-reverse","foreign-projection"])
def test_active_rollback_projection_requires_exact_reverse_lineage(tmp_path,monkeypatch,case):
    root=tmp_path/"install"
    root.mkdir()
    h=object.__new__(host.FreshHost)
    conf=tmp_path/"config"
    conf.write_bytes(ORIGINAL)
    original={"identity":host.identity(conf),"sha256":hashlib.sha256(ORIGINAL).hexdigest()}
    original_state={"config_identity":original["identity"],"config_sha256":original["sha256"]}
    h.read=lambda:original_state
    monkeypatch.setattr(host,"ROOT",root)
    tx.atomic_json(root/".install-units.json",{"files":[]})
    parent=host.identity(tmp_path)
    files=[]
    def record(row):
        files.append({"key":"configuration",**row})
        if case=="not-published":
            raise RuntimeError("fixture interrupted before replacement")
    if case=="not-published":
        with pytest.raises(RuntimeError,match="fixture interrupted"):
            upgrade.replace_owned_file(conf,parent_identity=parent,before=original,
                after=ORIGINAL+b"NEW_SETTING=true\n",record=record)
        rows=[files[0]]
        projected=original
        assert host.identity(conf)==original["identity"] and conf.read_bytes()==ORIGINAL
    else:
        forward=upgrade.replace_owned_file(conf,parent_identity=parent,before=original,
            after=ORIGINAL+b"NEW_SETTING=true\n",record=record)
        rows=[{"key":"configuration",**forward}]
        reverse_rows=[]
        projected=upgrade.revert_owned_file(conf,forward,ORIGINAL,
            record=lambda row:reverse_rows.append({"key":"rollback:configuration",**row}))
        reverse=reverse_rows[-1]
        if case=="foreign-reverse":
            reverse={**reverse,"parent_identity":{**parent,"inode":0}}
        rows.append(reverse)
    resources={"configuration":projected,"units":[]}
    if case=="foreign-projection":
        resources={"configuration":{**projected,"identity":{**projected["identity"],"inode":0}},"units":[]}
    if case in ("foreign-reverse","foreign-projection"):
        with pytest.raises(tx.RecoveryRequired):
            h._verify_rollback_projection({"execution":{"files":rows}},resources)
    else:
        h._verify_rollback_projection({"execution":{"files":rows}},resources)


def test_verified_payload_inventory_binds_content_not_directory_name(tmp_path):
    payload=tmp_path/"payload"
    payload.mkdir()
    (payload/"file").write_bytes(b"original")
    listing=payload/"SHA256SUMS"
    listing.write_text(hashlib.sha256(b"original").hexdigest()+"  file\n")
    expected=host.verified_payload_digest(payload)
    (payload/"file").write_bytes(b"substituted")
    with pytest.raises(ValueError,match="payload hash mismatch"):
        host.verified_payload_digest(payload)
    listing.write_text(hashlib.sha256(b"substituted").hexdigest()+"  file\n")
    assert host.verified_payload_digest(payload)!=expected


def terminal_fixture(root,source,staged,*,revision="old_revision",head="new_revision",
                     before="e"*64,after="f"*64,rollback=False):
    inputs={**evidence(),"revision":revision,"head":head,
        "configuration":{"before_sha256":before,"after_sha256":after,"added_keys":[]}}
    prepared=upgrade.candidate_evidence(source,staged,**inputs)
    upgrade.write(root,source,prepared)
    ok=lambda e:True
    def commit(e):
        row=e.row
        return {"candidate":row["candidate"],"source":row["source"],"head":row["candidate_head"],
            "tree_sha256":row["candidate_tree_sha256"],"configuration_sha256":row["configuration"]["after_sha256"],
            "plan_sha256":row["plan_sha256"],"backup_receipt":BACKUP_REF,"verified":True}
    if rollback:
        e=upgrade.Execution.start(root,source,prepared)
        e.save("ROLLING_BACK",rollback_resources={"configuration":{},"units":[]})
        e.save(status="ROLLED_BACK",rollback_verified=True)
    else:
        assert upgrade.run_transition(root,source,prepared,quiesce=ok,capture=lambda e:BACKUP_REF,
            configure=ok,update_units=ok,switch=ok,migrate=ok,activate=ok,verify=ok,commit=commit,rollback=ok)==0
    return upgrade.read(root,source)


def test_sequential_upgrade_history_preserves_terminal_receipts(tmp_path,monkeypatch):
    with tx.exclusive(tmp_path) as root:
        first=terminal_fixture(root,SOURCE,upgrade.begin(root,SOURCE,CANDIDATE))
        rejected={"version":"1.11.0","artifact_sha256":"1"*64}
        next_doc={"version":"1.12.0","artifact_sha256":"2"*64}
        last_doc={"version":"1.13.0","artifact_sha256":"3"*64}
        source,staged=upgrade.begin_successor(root,SOURCE,rejected,expected_previous=first)
        assert source["version"]==CANDIDATE["version"]
        rollback=terminal_fixture(root,source,staged,revision="new_revision",head="candidate2",
            before="f"*64,after="1"*64,rollback=True)
        source,staged=upgrade.begin_successor(root,SOURCE,next_doc,expected_previous=rollback)
        assert source["version"]==CANDIDATE["version"]
        second=terminal_fixture(root,source,staged,revision="new_revision",head="candidate3",
            before="f"*64,after="2"*64)
        source,staged=upgrade.begin_successor(root,SOURCE,last_doc,expected_previous=second)
        third=terminal_fixture(root,source,staged,revision="candidate3",head="candidate4",
            before="2"*64,after="3"*64)
        chain=upgrade.read_chain(root,SOURCE)
        assert chain==[first,rollback,second,third]
        assert upgrade.committed_versions(SOURCE,chain)==[last_doc,next_doc,CANDIDATE,
            upgrade.release_identity(SOURCE["version"],SOURCE["artifact_sha256"])]
        retained=upgrade.retained_releases(last_doc,upgrade.committed_versions(SOURCE,chain))
        assert retained["keep"]==[last_doc,next_doc,CANDIDATE]
        assert retained["cleanup_candidates"]==[upgrade.release_identity(SOURCE["version"],SOURCE["artifact_sha256"])]
        for prior in chain[:-1]:
            archived=upgrade.history_path(root,upgrade.digest(prior))
            assert tx.read_json(archived)==prior
            assert archived.stat().st_nlink==1
        with pytest.raises(tx.RecoveryRequired):
            upgrade.read(root,SOURCE)
    # The history reader is wired to the internal host inventory and never
    # claims that a terminal receipt proves actual host health.
    h=object.__new__(host.FreshHost)
    h.doc=SOURCE
    h.plan={"mode":"external"}
    monkeypatch.setattr(host,"ROOT",tmp_path)
    monkeypatch.setattr(host,"plan_digest",lambda plan:SOURCE["plan_sha256"])
    monkeypatch.setattr(host,"_committed_install_record_locked",lambda *args,**kw:SOURCE)
    history=h.upgrade_version_history()
    assert history["versions"]==upgrade.committed_versions(SOURCE,chain)
    assert history["receipt_count"]==4


@pytest.mark.parametrize("case",["missing","tamper","foreign-symlink","pending-predecessor",
    "stale-expected","repeated-version","downgrade","revision","configuration","archive-collision",
    "interrupted-publication","lost-ancestor","history-limit"])
def test_upgrade_history_refuses_uncertain_or_foreign_lineage(tmp_path,monkeypatch,case):
    next_doc={"version":"1.11.0","artifact_sha256":"1"*64}
    with tx.exclusive(tmp_path) as root:
        staged=upgrade.begin(root,SOURCE,CANDIDATE)
        if case=="pending-predecessor":
            with pytest.raises(tx.RecoveryRequired):
                upgrade.begin_successor(root,SOURCE,next_doc,expected_previous=staged)
            assert upgrade.read(root,SOURCE)==staged
            return
        first=terminal_fixture(root,SOURCE,staged)
        archived=upgrade.history_path(root,upgrade.digest(first))
        if case in ("stale-expected","repeated-version","downgrade","archive-collision","history-limit"):
            if case=="archive-collision":
                tx.atomic_json(archived,{"foreign":True})
            if case=="history-limit":
                monkeypatch.setattr(upgrade,"MAX_HISTORY",1)
            doc=CANDIDATE if case=="repeated-version" else SOURCE if case=="downgrade" else next_doc
            with pytest.raises((tx.RecoveryRequired,ValueError)):
                upgrade.begin_successor(root,SOURCE,doc,
                    expected_previous=staged if case=="stale-expected" else first)
            assert upgrade.read(root,SOURCE)==first
            if case=="archive-collision":
                assert tx.read_json(archived)=={"foreign":True}
            return
        if case=="interrupted-publication":
            write=upgrade.write
            with monkeypatch.context() as patch:
                def interrupted(*args,**kw):
                    raise RuntimeError("fixture interrupted before current publication")
                patch.setattr(upgrade,"write",interrupted)
                with pytest.raises(RuntimeError,match="fixture interrupted"):
                    upgrade.begin_successor(root,SOURCE,next_doc,expected_previous=first)
            assert tx.read_json(archived)==first and upgrade.read(root,SOURCE)==first
            assert upgrade.write is write
        source,row=upgrade.begin_successor(root,SOURCE,next_doc,expected_previous=first)
        if case in ("revision","configuration"):
            inputs={**evidence(),"revision":"wrong" if case=="revision" else "new_revision",
                "configuration":{"before_sha256":"1"*64 if case=="configuration" else "f"*64,
                    "after_sha256":"2"*64,"added_keys":[]}}
            with pytest.raises(tx.RecoveryRequired,match="lineage"):
                upgrade.write(root,source,upgrade.candidate_evidence(source,row,**inputs))
            assert upgrade.read(root,source)==row
        elif case in ("missing","tamper","foreign-symlink","lost-ancestor"):
            if case=="lost-ancestor":
                second=terminal_fixture(root,source,row,revision="new_revision",head="candidate2",
                    before="f"*64,after="2"*64)
                source,row=upgrade.begin_successor(root,SOURCE,{"version":"1.12.0","artifact_sha256":"2"*64},
                    expected_previous=second)
            if case=="tamper":
                tx.atomic_json(archived,{**first,"status":"PREPARING"})
            else:
                archived.unlink()
                if case=="foreign-symlink":
                    archived.symlink_to(root/upgrade.RECEIPT)
            with pytest.raises(tx.RecoveryRequired):
                upgrade.read_chain(root,SOURCE)
            with pytest.raises(tx.RecoveryRequired):
                upgrade.read(root,source)
        else:
            assert upgrade.read_chain(root,SOURCE)==[first,row]



def test_history_archive_atomic_publication_never_replaces_racing_file(tmp_path,monkeypatch):
    with tx.exclusive(tmp_path) as root:
        first=terminal_fixture(root,SOURCE,upgrade.begin(root,SOURCE,CANDIDATE))
        archive=upgrade.history_path(root,upgrade.digest(first))
        rename=tx.rename_noreplace
        def race(source,target):
            assert target==archive
            tx.atomic_json(target,{"foreign":True})
            rename(source,target)
        monkeypatch.setattr(tx,"rename_noreplace",race)
        with pytest.raises(FileExistsError):
            upgrade.begin_successor(root,SOURCE,{"version":"1.11.0","artifact_sha256":"1"*64},
                                    expected_previous=first)
        assert tx.read_json(archive)=={"foreign":True}
        assert upgrade.read(root,SOURCE)==first
        assert not list(root.glob(".install-journal-*"))
