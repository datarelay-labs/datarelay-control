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
    result=h._upgrade_candidate_inputs(candidate,CANDIDATE,tmp_path,workspace)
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
