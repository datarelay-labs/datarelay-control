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


@pytest.mark.parametrize("case",["ok","wrong-version","wrong-revision","wrong-config","no-config","tampered","collision",
    "recovery-plan","recovery-stale","recovery-tampered","recovery-pre-migration","recovery-no-archive",
    "recovery-running", "recovery-prepare-success", "recovery-prepare-confirm",
    "recovery-prepare-plan", "recovery-prepare-no-identity", "recovery-prepare-drift",
    "recovery-prepare-capture-error", "recovery-prepare-archive", "recovery-prepare-config",
    "recovery-prepare-after-drift", "recovery-prepare-restore-success",
    "recovery-prepare-restore-confirm", "recovery-prepare-restore-stale",
    "recovery-prepare-restore-safety-drift", "recovery-prepare-restore-identity",
    "recovery-prepare-restore-error", "recovery-prepare-restore-proof",
    "recovery-prepare-restore-verify"])
@pytest.mark.parametrize("linked",[False,True])
def test_pre_upgrade_backup_receipt_binds_rollback_target(tmp_path,monkeypatch,case,linked):
    import install_backup as backup
    # Use the actual native receipt verification/publication, with only
    # PostgreSQL TOC inspection substituted for this small byte fixture.
    folder=tmp_path/"backups"
    folder.mkdir(mode=0o700)
    journal=tmp_path/"journal"
    journal.mkdir()
    inputs=evidence()
    inputs["configuration"]["before_sha256"]=hashlib.sha256(ORIGINAL).hexdigest()
    recovery_env=ORIGINAL+b"NEW=1\n"
    if case.startswith("recovery-prepare-"):
        inputs["configuration"]["after_sha256"]=hashlib.sha256(recovery_env).hexdigest()
    source=SOURCE
    if linked:
        first=terminal_fixture(journal,SOURCE,upgrade.begin(journal,SOURCE,CANDIDATE),
            after=inputs["configuration"]["before_sha256"])
        source,staged=upgrade.begin_successor(journal,SOURCE,
            {"version":"1.11.0","artifact_sha256":"1"*64},expected_previous=first)
        inputs["revision"]=first["candidate_head"]
    else:
        staged=upgrade.begin(journal,source,CANDIDATE)
    prepared=upgrade.candidate_evidence(source,staged,**inputs)
    upgrade.write(journal,source,prepared)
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
        archived={"schema_version":1,"kind":"native_postgres_backup","version":source["version"],
                  "artifact_sha256":source["artifact_sha256"],"mode":source["mode"],
                  "revision":inputs["revision"],"dump":backup.fingerprint(directory,name),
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
        if linked:
            assert row["preparation_sha256"]==prepared["preparation_sha256"]
            changed={**staged,"previous_sha256":"8"*64}
            other=upgrade.candidate_evidence({**source,"previous_sha256":"8"*64},changed,**inputs)
            with pytest.raises(tx.RecoveryRequired):
                upgrade.verify_upgrade_backup(directory,label,other)
        if case.startswith("recovery-"):
            ref = {"name": label, "sha256": backup.fingerprint(directory,label)["sha256"],
                   "database_before": None}
            identity={"database":"fixture","role":"app","database_oid":42,"system_identifier":"12345",
                      "server_address":"127.0.0.1","port":5432,"version":160002,"primary":True}
            if case.startswith("recovery-prepare-") and case!="recovery-prepare-no-identity":
                ref["database_before"]=identity
            execution = upgrade.Execution.start(journal, source, prepared)
            for phase in ("BACKING_UP", "BACKED_UP", "CONFIGURING", "CONFIGURED", "UPDATING_UNITS",
                          "UNITS_UPDATED", "SWITCHING", "SWITCHED"):
                execution.advance(phase, **({"backup_receipt": ref} if phase == "BACKED_UP" else {}))
            if case != "recovery-pre-migration":
                execution.advance("MIGRATING")
            if case == "recovery-no-archive":
                execution.save(backup_receipt=None)
            if case != "recovery-running":
                execution.fail()
            expected = upgrade.digest(execution.row)
            if case == "recovery-stale":
                expected = "0"*64
            if case == "recovery-tampered":
                (folder/label).write_text(json.dumps({**row, "candidate": SOURCE}))
            before = (journal/upgrade.RECEIPT).read_bytes()
            if case.startswith("recovery-prepare-"):
                plan=upgrade.uncertain_upgrade_recovery_plan(journal,SOURCE,directory,
                    expected_receipt_sha256=expected)
                calls=[]
                def admit(e):
                    calls.append("admit")
                    changed=case=="recovery-prepare-drift" or (case=="recovery-prepare-after-drift" and "capture" in calls)
                    return {"database_identity":{**identity,"database_oid":43} if changed else identity,
                            "revision":prepared["source_revision"]}
                def capture(e,live,unchanged):
                    calls.append("capture")
                    assert e.row["status"]=="RECOVERY_REQUIRED"
                    assert e.row["execution"]["recovery"]["status"]=="BACKING_UP"
                    assert upgrade.read(journal,e.record)==e.row
                    if case=="recovery-prepare-capture-error":
                        raise RuntimeError("simulated backup failure")
                    assert unchanged() is True
                    safety_name="gdc-postgres-20261216T000001Z.dump"
                    cfg=safety_name.removesuffix(".dump")+".config.tar"
                    backup.put(directory,safety_name,data)
                    backup.put(directory,safety_name+".sha256",f"{hashlib.sha256(data).hexdigest()}  {safety_name}\n".encode())
                    backup.config_tar(directory,cfg,{
                        "etc/datarelay-control/datarelay-control.env":ORIGINAL if case=="recovery-prepare-config" else recovery_env,
                        "var/lib/datarelay-control/tls/server.crt":b"fixture-cert",
                        "var/lib/datarelay-control/tls/server.key":b"fixture-key"})
                    safety={**archived,**prepared["candidate"],"revision":live["revision"],
                            "dump":backup.fingerprint(directory,safety_name),"config":backup.fingerprint(directory,cfg)}
                    backup.put(directory,safety_name+".native.json",(json.dumps(safety)+"\n").encode())
                    if case=="recovery-prepare-archive":
                        (folder/safety_name).write_bytes(b"tampered")
                    return safety
                kwargs=dict(expected_receipt_sha256=expected,expected_plan_sha256=plan["recovery_plan_sha256"],
                    confirm="RECOVER",writers_quiesced=True,admit=admit,capture=capture)
                if case=="recovery-prepare-confirm": kwargs["confirm"]="UPGRADE"
                if case=="recovery-prepare-plan": kwargs["expected_plan_sha256"]="0"*64
                if case=="recovery-prepare-success" or case.startswith("recovery-prepare-restore-"):
                    result=upgrade.prepare_uncertain_recovery(journal,SOURCE,directory,**kwargs)
                    latest=upgrade.read_chain(journal,SOURCE)[-1]
                    assert result["status"]=="AWAITING_EXPLICIT_RESTORE"
                    assert result["receipt_sha256"]==upgrade.digest(latest)
                    assert latest["execution"]["recovery"]["status"]=="BACKED_UP"
                    assert latest["execution"]["recovery"]["safety"]==result["safety"]
                    assert latest["execution"]["migration_possible"] is True
                    assert not upgrade.upgrade_reconciliation_eligible(latest)
                    assert calls.count("capture")==1
                    # Original receipt binding is checked on every read.
                    changed={**latest,"execution":{**latest["execution"],"failed_phase":"ACTIVATING"}}
                    with pytest.raises(tx.RecoveryRequired):
                        upgrade.validate_binding(changed,execution.record)
                    if case.startswith("recovery-prepare-restore-"):
                        before_restore=latest
                        order=[]
                        def restore_admit(e):
                            order.append("admit")
                            return {**identity,"database_oid":43} if case.endswith("-identity") else identity
                        def restore(e,archive):
                            order.append("restore")
                            assert e.row["execution"]["recovery"]["status"]=="RESTORING"
                            assert upgrade.read(journal,e.record)==e.row
                            assert archive==archived
                            if case.endswith("-error"):
                                raise RuntimeError("fixture restore interrupted")
                            return {"archive":archive["dump"],"revision":prepared["source_revision"],
                                    "database_identity":{**identity,"database_oid":43} if case.endswith("-proof") else identity}
                        def verify(e,proof):
                            order.append("verify")
                            return not case.endswith("-verify")
                        opts=dict(expected_receipt_sha256=upgrade.digest(latest),confirm="RESTORE",
                            writers_quiesced=True,admit=restore_admit,restore=restore,verify=verify)
                        if case.endswith("-confirm"): opts["confirm"]="RECOVER"
                        if case.endswith("-stale"): opts["expected_receipt_sha256"]="0"*64
                        if case.endswith("-safety-drift"):
                            (folder/result["safety"]["archive"]["dump"]["name"]).write_bytes(b"changed")
                        if case.endswith("-success"):
                            restored=upgrade.restore_uncertain_recovery_database(journal,SOURCE,directory,**opts)
                            latest=upgrade.read_chain(journal,SOURCE)[-1]
                            assert restored["status"]=="AWAITING_RESOURCE_RECOVERY"
                            assert restored["receipt_sha256"]==upgrade.digest(latest)
                            assert latest["execution"]["recovery"]["status"]=="RESTORED"
                            assert latest["status"]=="RECOVERY_REQUIRED"
                            assert latest["execution"]["migration_possible"] is True
                            assert order==["admit","restore","verify"]
                        else:
                            with pytest.raises((tx.RecoveryRequired,ValueError,RuntimeError)):
                                upgrade.restore_uncertain_recovery_database(journal,SOURCE,directory,**opts)
                            latest=upgrade.read_chain(journal,SOURCE)[-1]
                            if case.endswith(("-confirm","-stale","-safety-drift","-identity")):
                                assert latest==before_restore and "restore" not in order
                            else:
                                assert latest["execution"]["recovery"]["status"]=="RESTORING"
                        count=len(order)
                        if latest!=before_restore:
                            with pytest.raises(tx.RecoveryRequired):
                                upgrade.restore_uncertain_recovery_database(journal,SOURCE,directory,
                                    **{**opts,"expected_receipt_sha256":upgrade.digest(latest)})
                            assert len(order)==count
                else:
                    with pytest.raises((tx.RecoveryRequired,ValueError,RuntimeError)):
                        upgrade.prepare_uncertain_recovery(journal,SOURCE,directory,**kwargs)
                    latest=upgrade.read_chain(journal,SOURCE)[-1]
                    if case in ("recovery-prepare-confirm","recovery-prepare-plan","recovery-prepare-no-identity","recovery-prepare-drift"):
                        assert (journal/upgrade.RECEIPT).read_bytes()==before
                        assert "capture" not in calls
                    else:
                        assert latest["execution"]["recovery"]["status"]=="BACKING_UP"
                        assert latest["execution"]["recovery"]["safety"] is None
                if "capture" in calls:
                    count=len(calls)
                    with pytest.raises(tx.RecoveryRequired):
                        upgrade.prepare_uncertain_recovery(journal,SOURCE,directory,**kwargs)
                    assert len(calls)==count
                return
            if case in ("recovery-plan", "recovery-running"):
                plan = upgrade.uncertain_upgrade_recovery_plan(journal,SOURCE,directory,
                    expected_receipt_sha256=expected)
                assert plan["status"] == "REQUIRES_EXPLICIT_RECOVERY"
                assert plan["source"] == prepared["source"] and plan["candidate"] == prepared["candidate"]
                assert plan["archive"]["sha256"] == ref["sha256"]
                assert plan["receipt_sha256"] == expected
                assert plan["failed_phase"] == "MIGRATING"
                assert not any(plan[key] for key in ("database_identity_recorded","live_database_verified",
                    "writers_excluded","recovery_authorized","automatic_replay_allowed"))
                assert plan["recovery_plan_sha256"] == upgrade.digest({k:v for k,v in plan.items()
                    if k!="recovery_plan_sha256"})
                assert "fixture-password" not in json.dumps(plan)
                h=object.__new__(host.FreshHost)
                h.doc=SOURCE
                h.plan={"mode": SOURCE["mode"]}
                h.verify_directory=host.identity
                monkeypatch.setattr(host,"ROOT",journal)
                monkeypatch.setattr(host,"STATE",tmp_path)
                monkeypatch.setattr(host,"plan_digest",lambda _:SOURCE["plan_sha256"])
                monkeypatch.setattr(host,"_committed_install_record_locked",lambda *a,**kw:SOURCE)
                assert h.plan_uncertain_upgrade_recovery(expected_receipt_sha256=expected)==plan
                h.doc={**SOURCE,"artifact_sha256":"9"*64}
                with pytest.raises(tx.RecoveryRequired,match="original identity differs"):
                    h.plan_uncertain_upgrade_recovery(expected_receipt_sha256=expected)
            else:
                with pytest.raises(tx.RecoveryRequired):
                    upgrade.uncertain_upgrade_recovery_plan(journal,SOURCE,directory,
                        expected_receipt_sha256=expected)
            assert (journal/upgrade.RECEIPT).read_bytes() == before
            return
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


@pytest.mark.parametrize("case",["success","missing-adapter","apply-error","interrupted","receipt-drift",
    "state-drift","configure-error","tampered-history","unverified-lock"])
def test_package_transition_journal_and_no_automatic_replay(tmp_path,monkeypatch,case):
    import install_packages as packages
    before={"status_sha256":"1"*64,"extended_states_sha256":"2"*64}
    after={**before,"status_sha256":"3"*64}
    state=before
    calls=[]
    actions=[{"package":"nginx","previous":"1.0","candidate":"1.1"}]
    monkeypatch.setattr(packages,"package_state",lambda:state)
    with tx.exclusive(tmp_path) as root:
        original={"schema_version":2,"fixture":"original"}
        tx.atomic_json(root/".install-packages.json",original)
        row=upgrade.candidate_evidence(SOURCE,upgrade.begin(root,SOURCE,CANDIDATE),
            **{**evidence(),"package_actions":actions})
        upgrade.write(root,SOURCE,row)
        def apply(e):
            nonlocal state
            calls.append("apt")
            assert e.row["phase"]=="BACKED_UP"
            assert e.row["execution"]["package_transition"]["status"]=="APPLYING"
            assert upgrade.read(root,SOURCE)==e.row
            folder=upgrade.package_transition_directory(root,e.row)
            folder.mkdir(mode=0o700)
            receipt={"schema_version":2,"status":"APPLIED","actions":actions,"effect_started":True,
                "before_package_state":before,"after_package_state":after,"lock_verified":True,
                "guards_restored":True,"host_marks_verified":True}
            if case=="unverified-lock": receipt["lock_verified"]=False
            if case=="receipt-drift": receipt["actions"]=[]
            tx.atomic_json(folder/".install-packages.json",receipt)
            state=after if case!="state-drift" else before
            if case=="interrupted": raise KeyboardInterrupt()
            return case!="apply-error"
        def configure(e):
            calls.append("configure")
            assert upgrade.verify_transition_packages(root,e.row,live=True)
            return case!="configure-error"
        def commit(e):
            return {"candidate":CANDIDATE,"source":row["source"],"head":row["candidate_head"],
                "tree_sha256":row["candidate_tree_sha256"],"configuration_sha256":row["configuration"]["after_sha256"],
                "plan_sha256":row["plan_sha256"],"backup_receipt":BACKUP_REF,"verified":True}
        args=dict(quiesce=lambda e:True,capture=lambda e:BACKUP_REF,configure=configure,update_units=lambda e:True,
            switch=lambda e:True,migrate=lambda e:True,activate=lambda e:True,verify=lambda e:True,commit=commit,
            rollback=lambda e:pytest.fail("package effects cannot be automatically rolled back"))
        if case=="missing-adapter":
            with pytest.raises(tx.RecoveryRequired): upgrade.run_transition(root,SOURCE,row,**args)
            assert upgrade.read(root,SOURCE)==row and not calls
            return
        args["apply_package_changes"]=apply
        if case=="interrupted":
            with pytest.raises(KeyboardInterrupt): upgrade.run_transition(root,SOURCE,row,**args)
            assert upgrade.read(root,SOURCE)["status"]=="RUNNING"
        else:
            code=upgrade.run_transition(root,SOURCE,row,**args)
            assert code==(0 if case in ("success","tampered-history") else 6)
        latest=upgrade.read(root,SOURCE)
        entry=latest["execution"]["package_transition"]
        assert entry["status"]==("APPLIED" if case in ("success","tampered-history","configure-error") else "APPLYING")
        assert tx.read_json(root/".install-packages.json")==original
        assert calls.count("apt")==1
        with pytest.raises(tx.RecoveryRequired): upgrade.run_transition(root,SOURCE,row,**args)
        assert calls.count("apt")==1
        if case in ("success","tampered-history"):
            assert upgrade.verify_transition_packages(root,latest,live=True)
            state=before
            assert upgrade.verify_transition_packages(root,latest)
            with pytest.raises(tx.RecoveryRequired): upgrade.verify_transition_packages(root,latest,live=True)
            if case=="tampered-history":
                path=upgrade.package_transition_directory(root,latest)/".install-packages.json"
                receipt=tx.read_json(path)
                tx.atomic_json(path,{**receipt,"fixture":"changed"})
                with pytest.raises(tx.RecoveryRequired): upgrade.verify_transition_packages(root,latest)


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
            assert execution.row["execution"]["migration_possible"] is False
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
            observed=[]
            with tx.observe_failures(observed.append):
                code=upgrade.run_transition(root,SOURCE,row,rollback=rollback,**args)
            result=upgrade.read(root,SOURCE)
            phase_by_case={"quiesce":"QUIESCING","capture":"BACKING_UP","configure":"CONFIGURING",
                           "units":"UPDATING_UNITS","switch":"SWITCHING","migration":"MIGRATING",
                           "activate":"ACTIVATING","verify":"VERIFYING","commit":"COMMITTING",
                           "rollback-failure":"SWITCHING"}
            expected=[] if case=="success" else ["upgrade."+phase_by_case[case]]
            if case=="rollback-failure":
                expected.append("upgrade-compensation.ROLLING_BACK")
            assert [item["stage"] for item in observed]==expected
            for item in observed:
                assert set(item)=={"stage","error_type","sites"}
                assert "injected" not in json.dumps(item) and str(tmp_path) not in json.dumps(item)
                assert any(site["file"]=="install_upgrade.py" for site in item["sites"])
            if case=="success":
                assert code==0 and result["status"]=="COMMITTED"
                assert result["execution"]["active_sha256"]==upgrade.digest(result["execution"]["active"])
            elif case in ("migration","activate","verify","commit","rollback-failure"):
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


@pytest.mark.parametrize("phase", ["QUIESCING", "CONFIGURING"])
@pytest.mark.parametrize("observer_fails", [False, True])
def test_rollback_failure_observer_preserves_recovery_and_redacts(monkeypatch, phase, observer_fails):
    class Execution:
        row = {"status": "RUNNING", "phase": "QUIESCING", "rollback_plan": {}}
        def advance(self, phase, **evidence):
            self.row["phase"] = phase
        def fail(self):
            self.row["status"] = "RECOVERY_REQUIRED"
    e=Execution()
    monkeypatch.setattr(upgrade.RollbackExecution, "begin", lambda *a, **kw: e)
    def fail(_):
        raise RuntimeError("private database URL")
    seen=[]
    def observe(item):
        seen.append(item)
        if observer_fails:
            raise RuntimeError("private observer detail")
    ok=lambda _: True
    with tx.observe_failures(observe):
        code=upgrade.run_rollback(None, {}, {}, expected_plan={}, confirm="ROLLBACK",
            writers_quiesced=True, quiesce=fail if phase=="QUIESCING" else ok,
            capture=lambda _: {}, configure=fail, update_units=ok, switch=ok,
            restore=ok, activate=ok, verify=ok)
    assert code==6 and e.row["status"]=="RECOVERY_REQUIRED"
    assert e.row["phase"]==phase
    assert [item["stage"] for item in seen]==["rollback."+phase]
    assert seen[0]["error_type"]=="RuntimeError"
    assert "private" not in json.dumps(seen)
    assert any(site["file"]=="install_upgrade.py" for site in seen[0]["sites"])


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
            assert calls[-1]=="migrate" and "rollback" not in calls
            assert upgrade.read(root,record)["phase"]=="MIGRATING"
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



@pytest.mark.parametrize("case",["wrong-version","wrong-preparation","unknown-kind","two-pending",
    "runtime-verified-unit","restore-verified-incomplete","restore-wrong-head","unit-invalid-inventory"])
def test_maintenance_record_rejects_invalid_identity_and_phase(tmp_path,case):
    with tx.exclusive(tmp_path) as root:
        first=terminal_fixture(root,SOURCE,upgrade.begin(root,SOURCE,CANDIDATE))
        binding=upgrade.maintenance_binding(first)
        pointer={**binding,"status":"PUBLISHING","target":"releases/"+binding["version"]}
        runtime={**binding,"status":"STARTING","unit":svc.API}
        entries={"current_repair":pointer}
        if case=="wrong-version":
            pointer["version"]=SOURCE["version"]
        elif case=="wrong-preparation":
            pointer["preparation_sha256"]="0"*64
        elif case=="unknown-kind":
            entries={"foreign":pointer}
        elif case=="two-pending":
            entries["runtime_repair"]=runtime
        elif case=="runtime-verified-unit":
            entries={"runtime_repair":{**runtime,"status":"VERIFIED"}}
        elif case.startswith("restore-"):
            entries={"restore":{**binding,"status":"VERIFIED","phase":"VERIFYING" if case=="restore-verified-incomplete" else "COMPLETE",
                "head":"wrong" if case=="restore-wrong-head" else first["candidate_head"],"source":{},"pre_restore":{}}}
        else:
            entries={"unit_repair":{**binding,"status":"VERIFIED","files":[{"foreign":True}]}}
        invalid={**first,"execution":{**first["execution"],"maintenance":entries}}
        with pytest.raises(tx.RecoveryRequired):
            upgrade.write(root,SOURCE,invalid)
        assert upgrade.read(root,SOURCE)==first


def test_stale_source_cannot_read_or_write_successor_after_reversal(tmp_path):
    with tx.exclusive(tmp_path) as root:
        first=terminal_fixture(root,SOURCE,upgrade.begin(root,SOURCE,CANDIDATE))
        stale,staged=upgrade.begin_successor(root,SOURCE,
            {"version":"1.11.0","artifact_sha256":"1"*64},expected_previous=first)
        reversed_row=terminal_fixture(root,stale,staged,revision="new_revision",head="candidate2",
            before="f"*64,after="1"*64,rollback=True)
        current,row=upgrade.begin_successor(root,SOURCE,
            {"version":"1.12.0","artifact_sha256":"2"*64},expected_previous=reversed_row)
        assert stale["version"]==current["version"] and stale["artifact_sha256"]==current["artifact_sha256"]
        assert stale["previous_sha256"]!=current["previous_sha256"]
        with pytest.raises(tx.RecoveryRequired,match="identity differs"):
            upgrade.read(root,stale)
        with pytest.raises(tx.RecoveryRequired,match="identity differs"):
            upgrade.write(root,stale,row)
        assert upgrade.read(root,current)==row
        assert upgrade.read_chain(root,SOURCE)==[first,reversed_row,row]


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



@pytest.mark.parametrize("case",["retention-evidence","retention-stale","retention-history","retention-archive-only","retention-pending","retention-tampered","retention-keep","retention-missing-active","retention-wrong-identity","retention-execute","retention-interrupted","retention-foreign","retention-unconfirmed","retention-reappeared","uninstall-plan","uninstall-plan-foreign-root","uninstall-plan-foreign-release","uninstall-plan-release-drift","uninstall-plan-unit-drift","uninstall-run-success","uninstall-run-stale","uninstall-run-unconfirmed","uninstall-run-file-gap","uninstall-run-detach-gap","uninstall-run-release-gap","uninstall-run-foreign","uninstall-run-retained-plan","uninstall-run-retained-config","uninstall-run-retained-bundle","uninstall-run-retained-db","uninstall-run-retained-purge","uninstall-run-retained-identity","uninstall-run-retained-stage","uninstall-run-retained-stage-gap","uninstall-run-retained-stage-graph","uninstall-run-retained-stage-drift","uninstall-run-retained-stage-activate-success","uninstall-run-retained-stage-activate-gap","uninstall-run-retained-stage-activate-unknown","uninstall-run-retained-stage-activate-projection","uninstall-run-retained-stage-activate-archive","uninstall-run-retained-stage-activate-stale","uninstall-run-retained-stage-activate-drift","uninstall-run-retained-stage-activate-nginx","uninstall-run-retained-stage-activate-dedicated","success","rollback","staged","config-drift","unit-drift",
    "foreign-inode","historical-seal","missing-archive","pending","wrong-payload","wrong-bundle",
    "stage-success","stage-source-drift","stage-failure","stage-repeat",
    "execute-success","execute-reversal","execute-migration-error","execute-activation-error",
    "execute-backup-error","execute-source-drift","execute-package-drift","execute-unconfirmed",
    "execute-active-payload-drift","execute-after-reversal","execute-candidate-drift",
    "execute-packages-success","execute-packages-unconfirmed","execute-packages-error","execute-packages-source-incompatible",
    "execute-packages-recover-config","execute-packages-recover-health","execute-packages-recover-unknown",
    "execute-reconcile-success","execute-reconcile-stale","execute-reconcile-archive",
    "execute-reconcile-candidate","execute-reconcile-source","execute-reconcile-unit",
    "execute-reconcile-head","execute-reconcile-runtime","execute-reconcile-unconfirmed",
    "execute-reconcile-endpoint","reconcile-first-running","reconcile-first-verify","reconcile-first-commit",
    "reconcile-first-recovery-success","reconcile-first-recovery-writers","reconcile-first-recovery-identity",
    "recovery-linked-success","recovery-linked-packages-success","recovery-linked-packages-drift","recovery-linked-packages-incompatible","recovery-linked-packages-migration-success","reconcile-first-recovery-dedicated-success",
    "reconcile-first-recovery-external-nonempty","reconcile-first-recovery-health-success",
    "reconcile-first-recovery-reverse-success",
    "repair-pointer","repair-pointer-reversal","repair-pointer-reconcile","repair-pointer-foreign",
    "repair-runtime","repair-runtime-reconcile","repair-runtime-foreign","repair-wrong-bundle",
    "repair-then-successor","repair-first","repair-first-reversed","repair-unit","repair-unit-reversal","repair-unit-reconcile",
    "repair-unit-foreign","repair-unit-repeat","execute-after-unit-repair",
    "restore-success","restore-after-reversal","restore-older","restore-migration-error",
    "restore-reconcile","restore-tampered","restore-foreign","restore-unconfirmed",
    "restore-nonempty","restore-after-repair","restore-head-drift","restore-dedicated-success",
    "restore-dedicated-reconcile","restore-dedicated-identity-drift","restore-dedicated-recreate-error",
    "restore-dedicated-reconcile-drift","rollback-plan-latest","rollback-plan-older",
    "rollback-plan-after-reversal","rollback-plan-after-repair","rollback-plan-foreign",
    "rollback-plan-archive-drift","rollback-plan-receipt-drift","rollback-plan-target-drift",
    "rollback-plan-graph-drift","rollback-plan-config-drift","rollback-plan-pending",
    "rollback-plan-run-latest","rollback-plan-run-older","rollback-plan-run-after-repair",
    "rollback-plan-run-uncertain","rollback-plan-run-reconcile","rollback-plan-run-unconfirmed",
    "rollback-plan-run-missing-safety","rollback-plan-run-missing-file",
    "rollback-plan-host-success","rollback-plan-host-older","rollback-plan-host-reconcile",
    "rollback-plan-host-recreate-error","rollback-plan-host-db-drift","rollback-plan-host-archive-drift",
    "rollback-plan-host-stale","rollback-plan-host-unconfirmed","rollback-plan-host-external",
    "rollback-plan-host-safety-drift","rollback-plan-host-reconcile-drift","rollback-plan-host-next",
    "rollback-plan-host-directory-drift","rollback-plan-host-source-drift",
    "rollback-plan-host-dba-success","rollback-plan-host-dba-nonempty","rollback-plan-host-dba-identity",
    "rollback-plan-host-dba-writers","rollback-plan-host-dba-stale","rollback-plan-host-dba-archive",
    "rollback-plan-host-dba-uncertain","rollback-plan-host-dba-reconcile"])
def test_linked_host_resource_admission_and_successor_staging(tmp_path,monkeypatch,case):
    from types import SimpleNamespace
    dedicated=case=="uninstall-run-retained-stage-activate-dedicated" or case.startswith(("restore-dedicated-","reconcile-first-recovery-dedicated-")) or (case.startswith("rollback-plan-host-") and case!="rollback-plan-host-external" and not case.startswith("rollback-plan-host-dba-"))
    root=tmp_path/"install"
    state_dir=tmp_path/"state"
    etc=tmp_path/"etc"
    systemd=tmp_path/"systemd"
    tmpfiles=tmp_path/"tmpfiles"
    nginx_dir=tmp_path/"nginx"
    payload=tmp_path/"payload"
    active_payload=tmp_path/"active-payload"
    for directory in (state_dir, etc, systemd, tmpfiles, nginx_dir, payload, active_payload):
        directory.mkdir()
    (state_dir/"tls").mkdir()
    (state_dir/"backups").mkdir(mode=0o700)
    (etc/"env.d").mkdir(mode=0o750)
    old=candidate_tree(root/"releases"/SOURCE["version"])
    new=candidate_tree(root/"releases"/CANDIDATE["version"])
    second_doc={"version":"1.11.0","artifact_sha256":"1"*64}
    second=candidate_tree(root/"releases"/second_doc["version"])
    last_doc={"version":"1.12.0","artifact_sha256":"2"*64}
    for release,comment in ((new,b"first"),(second,b"second")):
        path=release/"packaging/native/systemd"/svc.API
        path.write_bytes(path.read_bytes()+b"\n# "+comment+b"\n")
    (second/ENV_TEMPLATE).write_text((second/ENV_TEMPLATE).read_text()+"SUCCESSOR_SETTING=true\n")
    (root/"current").symlink_to("releases/"+old.name)
    conf=etc/"env"
    conf.write_bytes(ORIGINAL)
    conf.chmod(0o640)
    svc.stage_files(old,root,dedicated=dedicated,systemd=systemd,tmpfiles=tmpfiles)
    original_units=(root/".install-units.json").read_bytes()
    plan={"mode":"dedicated" if dedicated else "external","packages":[]}
    if "-activate-" in case:
        plan.update(http_port=18080,https_port=18443,pg_port=55433,api_port=18000,server_name="_",
                    shared_nginx_ports=[],installation_authorized=False,requires_activation_checks=[])
    if dedicated:
        plan["pg_port"]=55433
    original={**SOURCE,"mode":plan["mode"],"plan_sha256":host.plan_digest(plan)}
    h=object.__new__(host.FreshHost)
    h.release,h.config,h.doc,h.plan,h.dedicated=old,conf,SOURCE,plan,dedicated
    h.payload,h.workspace=payload,tmp_path
    h.receipt=root/".install-host.json"
    h.units=SimpleNamespace(state=lambda name:{"UnitFileState":"enabled",
        "ActiveState":"inactive" if name==svc.MIGRATE else "active"},
        maintenance_snapshot=lambda:{"fixture":"active"})
    h.owned_directories_confirmed=lambda state:True
    h.verify_directory=host.identity
    h.reinstall_health=lambda:True
    monkeypatch.setattr(host,"ROOT",root)
    monkeypatch.setattr(host,"STATE",state_dir)
    monkeypatch.setattr(host,"ETC",etc)
    monkeypatch.setattr(host,"RUNTIME",tmp_path/"runtime")
    log_dir=tmp_path/"operator-logs"
    log_dir.mkdir()
    monkeypatch.setattr(host,"LOG",log_dir)
    monkeypatch.setattr(host.nginx,"NGINX_DIR",nginx_dir)
    monkeypatch.setattr(svc,"SYSTEMD",systemd)
    monkeypatch.setattr(svc,"TMPFILES_DIR",tmpfiles)
    inspect=svc.inspect_published_files
    monkeypatch.setattr(svc,"inspect_published_files",lambda *a,**kw:inspect(*a,**{
        **kw,"systemd":systemd,"tmpfiles":tmpfiles}))
    verify_upgrade=svc.verify_upgrade_files
    monkeypatch.setattr(svc,"verify_upgrade_files",lambda *a,**kw:verify_upgrade(*a,**{
        **kw,"systemd":systemd,"tmpfiles":tmpfiles}))
    apply_units=svc.apply_upgrade_files
    monkeypatch.setattr(svc,"apply_upgrade_files",lambda *a,**kw:apply_units(*a,**{
        **kw,"systemd":systemd,"tmpfiles":tmpfiles}))
    verify_units=svc.verify_published_files
    monkeypatch.setattr(svc,"verify_published_files",lambda *a,**kw:verify_units(*a,**{
        **kw,"systemd":systemd,"tmpfiles":tmpfiles}))
    repair_units=svc.repair_missing_files
    monkeypatch.setattr(svc,"repair_missing_files",lambda *a,**kw:repair_units(*a,**{
        **kw,"systemd":systemd,"tmpfiles":tmpfiles}))
    monkeypatch.setattr(host.prepare.verifier,"verify_inventory",lambda path:None)
    monkeypatch.setattr(host.packages.planner,"plan",lambda *a,**kw:{"install_actions":[]})
    def seal(path):
        return upgrade.digest([(str(p.relative_to(path)),hashlib.sha256(p.read_bytes()).hexdigest())
            for p in sorted(path.rglob("*")) if p.is_file()])
    if case.startswith(("retention-","uninstall-run-")):
        for tree in (old, new, second):
            host.prepare.seal_release(tree)
        seal=host.prepare.sealed_tree_digest
    else:
        monkeypatch.setattr(host.prepare,"sealed_tree_digest",seal)
    for name in ("server.crt","server.key"):
        (state_dir/"tls"/name).write_bytes(name.encode())
    (root/".install-tls.crt").write_bytes(b"trust")
    site=nginx_dir/host.nginx.SITE
    site.write_bytes(b"fixture site")
    site.chmod(0o644)
    info=site.stat()
    tx.atomic_json(root/".install-nginx.json",{"schema_version":1,"device":info.st_dev,
        "inode":info.st_ino,"sha256":host.packages.digest(site)})
    tx.atomic_json(root/".install-packages.json",{"schema_version":2,"status":"APPLIED",
        "actions":[],"effect_started":False})
    initial={"release_status":"PREPARED","release_identity":host.identity(old),
        "release_tree_sha256":seal(old),"config_identity":host.identity(conf),
        "config_sha256":host.packages.digest(conf),"migration_verified":True,"health_verified":True,
        "nginx_activation":"ACTIVE","external_admitted":True,
        "tls_server_crt":owned(state_dir/"tls/server.crt"),
        "tls_server_key":owned(state_dir/"tls/server.key"),"tls_trust":owned(root/".install-tls.crt")}
    if dedicated:
        pgdata,pgconf=tmp_path/"pgdata",tmp_path/"pgconf"
        pgdata.mkdir()
        pgconf.mkdir()
        monkeypatch.setattr(host,"PGDATA",pgdata)
        monkeypatch.setattr(host,"PGCONF",pgconf)
        h.cluster_state=lambda:[{"port":55433,"pgdata":str(pgdata),"running":True}]
        initial.update(cluster="BOOTSTRAPPED",pgdata_identity=host.identity(pgdata),
                       pgconf_identity=host.identity(pgconf))
    # Real original installation evidence, including state inode and receipt digests.
    original={**original,"schema_version":2,"status":"INSTALL_VERIFIED","result":"success"}
    state_bytes=(json.dumps(original,sort_keys=True,indent=2)+"\n").encode()
    state_file=state_dir/"install-state.json"
    state_file.write_bytes(state_bytes)
    state_file.chmod(0o600)
    tx.atomic_json(root/".install-transaction.json",{"schema_version":1,"operation":"install",
        "status":"COMMITTED","version":original["version"],"artifact_sha256":original["artifact_sha256"],
        "plan_sha256":original["plan_sha256"],"mode":original["mode"],
        "phases":[{"name":name,"status":"APPLIED"} for name in tx.PHASES]})
    initial.update(schema_version=1,final_state="VERIFIED",version=original["version"],
        artifact_sha256=original["artifact_sha256"],plan_sha256=original["plan_sha256"],
        state_file=host.identity(state_file),projection_sha256=hashlib.sha256(state_bytes).hexdigest(),
        directories={str(path):{"status":"CREATED","identity":host.identity(path)} for path in (state_dir,log_dir)},
        resource_receipts=host.resource_receipt_digests(root))
    h.save(initial)
    assert host.committed_install_record(root,state_dir)==original
    (active_payload/"SHA256SUMS").write_text("fixture inventory")
    (payload/"SHA256SUMS").write_text("original fixture inventory")
    payload_digest=host.packages.digest(active_payload/"SHA256SUMS")
    revision="old_revision"
    combined=case.startswith("recovery-linked-packages-")
    pkg_actions=[{"package":"nginx","previous":"1.0","candidate":"1.1"}]
    pkg_before={"status_sha256":"1"*64,"extended_states_sha256":"2"*64}
    pkg_after={**pkg_before,"status_sha256":"3"*64}
    pkg_state=pkg_before
    pkg_calls=[]
    def commit_transition(source,staged,source_release,target,head,*,reverse=False):
        nonlocal revision,pkg_state
        with_packages=combined and source_release==new
        before=owned(conf)
        old_body=conf.read_bytes()
        after,configuration=upgrade.config_transition(source_release,target,old_body)
        units=upgrade.unit_transition(source_release,target,dedicated=dedicated)
        prepared=upgrade.candidate_evidence(source,staged,identity=host.identity(target),
            tree_sha256=seal(target),revision=revision,head=head,configuration=configuration,
            units=units,package_actions=pkg_actions if with_packages else [],payload_sha256=payload_digest)
        upgrade.write(root,source,prepared)
        def configure(e):
            if after!=old_body:
                upgrade.replace_owned_file(conf,parent_identity=host.identity(etc),before=before,after=after,
                    record=lambda r:e.record_file({"key":"configuration",**r}))
            return True
        def update_units(e):
            old_files=svc.expected_files(source_release,dedicated=dedicated)
            new_files=svc.expected_files(target,dedicated=dedicated)
            for key in old_files:
                if old_files[key]==new_files[key]: continue
                path={"unit":systemd,"tmpfiles":tmpfiles}[key[0]]/key[1]
                upgrade.replace_owned_file(path,parent_identity=host.identity(path.parent),before=owned(path),
                    after=new_files[key],record=lambda r,k=key:e.record_file({"key":"unit:"+k[0]+":"+k[1],**r}))
            return True
        def switch(e):
            return tx.switch_current(root,expected="releases/"+source_release.name,target="releases/"+target.name)
        def commit(e):
            return {"candidate":e.row["candidate"],"source":e.row["source"],"head":head,
                "tree_sha256":seal(target),"configuration_sha256":configuration["after_sha256"],
                "plan_sha256":e.row["plan_sha256"],"backup_receipt":e.row["execution"]["backup_receipt"],"verified":True}
        def rollback(e):
            _,baseline=h.history_resource_projection(h.read(),upgrade.read_chain(root,original)[:-1])
            config=owned(conf)
            overlays={(r["kind"],r["name"]):r for r in baseline.get("unit_repair",{}).get("files",[])}
            for item in list(e.row["execution"]["files"]):
                key=item["key"]
                if key=="configuration":
                    path,body=conf,old_body
                else:
                    _,kind,name=key.split(":",2)
                    path={"unit":systemd,"tmpfiles":tmpfiles}[kind]/name
                    body=svc.expected_files(source_release,dedicated=dedicated)[kind,name]
                result=upgrade.revert_owned_file(path,item,body,
                    record=lambda r,k=key:e.record_file({"key":"rollback:"+k,**r}))
                if key=="configuration":
                    config=result
                else:
                    overlays[kind,name]={"kind":kind,"name":name,"status":"PUBLISHED",
                        "device":result["identity"]["device"],"inode":result["identity"]["inode"],"sha256":result["sha256"]}
            e.save(rollback_resources={"configuration":config,"units":list(overlays.values())})
            return True
        ok=lambda e:True
        def capture(e):
            if not case.startswith(("rollback-plan-","reconcile-first-","recovery-linked-")):
                return BACKUP_REF
            # Test-only archive and real protected receipt publication.
            folder=state_dir/"backups"
            monkeypatch.setattr(host.backup,"archive_list",lambda stream:b"1; 1259 100 TABLE public fixture fixture\n")
            name="gdc-postgres-20261216T00000"+("1" if source_release==old else "2")+"Z.dump"
            config_name=name.removesuffix(".dump")+".config.tar"
            with host.backup.private_directory(folder) as directory:
                data=b"PGDMPfixture"
                host.backup.put(directory,name,data)
                host.backup.put(directory,name+".sha256",f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode())
                host.backup.config_tar(directory,config_name,{
                    "etc/datarelay-control/datarelay-control.env":old_body,
                    "var/lib/datarelay-control/tls/server.crt":(state_dir/"tls/server.crt").read_bytes(),
                    "var/lib/datarelay-control/tls/server.key":(state_dir/"tls/server.key").read_bytes()})
                archived={"schema_version":1,"kind":"native_postgres_backup",
                    "version":source["version"],"artifact_sha256":source["artifact_sha256"],
                    "mode":source["mode"],"revision":revision,"dump":host.backup.fingerprint(directory,name),
                    "config":host.backup.fingerprint(directory,config_name)}
                host.backup.put(directory,name+".native.json",(json.dumps(archived)+"\n").encode())
                label,_=upgrade.publish_upgrade_backup(directory,prepared,archived)
                identity={"database":"fixture","role":"fixture","database_oid":42,"system_identifier":"12345",
                          "server_address":"127.0.0.1","port":5432,"version":160002,"primary":True}
                if dedicated and "recovery" in case:
                    identity={"system_identifier":"12345","database_oid":42,"sessions":0}
                return {"name":label,"sha256":host.backup.fingerprint(directory,label)["sha256"],
                        "database_before":identity if "recovery" in case else None}
        def interrupt(e):
            if case=="reconcile-first-running":
                raise KeyboardInterrupt()
            raise RuntimeError("fixture interruption")
        recovery_interrupt=case.startswith("reconcile-first-recovery-") or (case.startswith("recovery-linked-") and source_release==new)
        def apply_package_changes(e):
            nonlocal pkg_state
            pkg_calls.append("apt")
            pkg_state=pkg_after
            directory=upgrade.package_transition_directory(root,e.row)
            directory.mkdir(mode=0o700)
            tx.atomic_json(directory/".install-packages.json",{
                "schema_version":2,"status":"APPLIED","actions":pkg_actions,
                "effect_started":True,"before_package_state":pkg_before,"after_package_state":pkg_after,
                "lock_verified":True,"guards_restored":True,"host_marks_verified":True})
            return True
        def migrate(e):
            if with_packages and case.endswith("-migration-success"):
                raise RuntimeError("fixture migration interruption")
            return True
        if with_packages:
            monkeypatch.setattr(host.packages,"package_state",lambda:pkg_state)
        callbacks=dict(quiesce=ok,capture=capture,configure=configure,update_units=update_units,
            switch=(lambda e:False) if reverse else switch,migrate=migrate,
            apply_package_changes=apply_package_changes if with_packages else None,
            activate=interrupt if case=="reconcile-first-running" else ok,
            verify=interrupt if case=="reconcile-first-verify" or recovery_interrupt else ok,
            commit=interrupt if case=="reconcile-first-commit" else commit,rollback=rollback)
        if case=="reconcile-first-running":
            with pytest.raises(KeyboardInterrupt):
                upgrade.run_transition(root,source,prepared,**callbacks)
        else:
            status=upgrade.run_transition(root,source,prepared,**callbacks)
            assert status==(6 if case.startswith("reconcile-first-") or recovery_interrupt else 5 if reverse else 0)
        if not reverse and not (with_packages and case.endswith("-migration-success")): revision=head
        return upgrade.read(root,source)
    with tx.exclusive(root):
        first=commit_transition(original,upgrade.begin(root,original,CANDIDATE),old,new,"head1",reverse=case=="repair-first-reversed")
        if case in ("repair-first","repair-first-reversed") or case.startswith("reconcile-first-"):
            terminal=first
            active=old if case=="repair-first-reversed" else new
            active_doc=SOURCE if case=="repair-first-reversed" else CANDIDATE
        else:
            source,staged=upgrade.begin_successor(root,original,second_doc,expected_previous=first)
        if case in ("repair-first","repair-first-reversed") or case.startswith("reconcile-first-"):
            pass
        elif case=="staged":
            terminal=None
            active=new
            active_doc=CANDIDATE
        elif case in ("pending","rollback-plan-pending"):
            inputs={"identity":host.identity(second),"tree_sha256":seal(second),
                "revision":"head1","head":"head2",
                "configuration":upgrade.config_transition(new,second,conf.read_bytes())[1],
                "units":upgrade.unit_transition(new,second,dedicated=dedicated),
                "package_actions":[],"payload_sha256":payload_digest}
            prepared=upgrade.candidate_evidence(source,staged,**inputs)
            upgrade.write(root,source,prepared)
            upgrade.Execution.start(root,source,prepared)
            active=new
            active_doc=CANDIDATE
            terminal=None
        else:
            reversed_source=case in ("rollback","execute-after-reversal","repair-pointer-reversal","repair-unit-reversal","restore-after-reversal","rollback-plan-after-reversal")
            terminal=commit_transition(source,staged,new,second,"head2",reverse=reversed_source)
            active=new if reversed_source else second
            active_doc=CANDIDATE if reversed_source else second_doc
    monkeypatch.setattr(db,"migration_check",lambda release,config,*,fresh:
        {"repo_heads":[revision],"db_revision_is_head":True} if release==active else
        pytest.fail("incorrect active DB release"))
    monkeypatch.setattr(db,"read_config",lambda *args:{"DATABASE_URL":"postgresql://fixture@localhost/fixture"})
    original_host=h.receipt.read_bytes()
    saved=(root/upgrade.RECEIPT).read_bytes()
    with tx.exclusive(root):
        assert host._committed_install_record_locked(root,state_dir,allow_upgrade=True)==original
        with pytest.raises(tx.RecoveryRequired,match="upgrade transition requires reconciliation"):
            host._committed_install_record_locked(root,state_dir)
    assert h.upgrade_version_history()["receipt_count"]==(1 if case in ("repair-first","repair-first-reversed") or case.startswith("reconcile-first-") else 2)
    if case.startswith("uninstall-run-"):
        h.database_url=None if dedicated else "postgresql://fixture@localhost/fixture"
        h.update(install_plan=plan)
        retained=case.startswith("uninstall-run-retained-")
        if retained:
            import install_purge as purge
            uid,gid=10001,10002
            h.update(account="CREATED",service_uid=uid,service_gid=gid)
            monkeypatch.setattr(purge,"account_state",lambda:{"user":{"uid":uid,"gid":gid,
                "home":str(state_dir),"shell":"/usr/sbin/nologin"},"group":gid})
            monkeypatch.setattr(purge,"require_idle_account",lambda *a:None)
            retained_identity={"mode":"dedicated" if dedicated else "external","system_identifier":"123456","database_oid":42}
            monkeypatch.setattr(h,"retained_database_identity",lambda release:dict(retained_identity))
        original_host=h.receipt.read_bytes()
        args=dict(active_payload=active_payload,active_doc=active_doc,active_workspace=tmp_path)
        plan=h.plan_uninstall(**args)
        evidence=host.uninstall_evidence_dir(root)
        moved=evidence/"retained-root"
        stopped=False
        disabled=False
        unloaded=False
        calls=[]
        def stop():
            nonlocal stopped
            calls.append("stop")
            stopped=True
            return True
        def ctl(*cmd):
            nonlocal disabled,unloaded
            if cmd==("disable",svc.TARGET):
                assert stopped
                disabled=True
            elif cmd==("daemon-reload",):
                assert stopped and disabled
                unloaded=True
            else:
                pytest.fail("unexpected systemd effect")
            calls.append(cmd[0])
        h.units.quiesce_for_restore=stop
        h.units.ctl=ctl
        h.units.uninstall_stopped=lambda:stopped and disabled
        h.units.uninstall_unloaded=lambda:unloaded
        h.checked=lambda *cmd,**kw: "active" if cmd[1]=="is-active" else calls.append("nginx-reload")
        monkeypatch.setattr(host.nginx,"config_valid",lambda result:True)
        monkeypatch.setattr(host,"command",lambda *a,**kw:None)
        before_config=conf.read_bytes()
        before_state=(state_dir/"install-state.json").read_bytes()
        opts=dict(expected_plan_sha256=plan["uninstall_plan_sha256"],confirm="UNINSTALL",**args)
        if case=="uninstall-run-stale":
            opts["expected_plan_sha256"]="0"*64
        if case=="uninstall-run-unconfirmed":
            opts["confirm"]="WRONG"
        if case in ("uninstall-run-stale","uninstall-run-unconfirmed"):
            with pytest.raises((tx.RecoveryRequired,ValueError)):
                h.execute_uninstall(**opts)
            assert not calls and not evidence.exists() and root.exists()
            return
        original_atomic=tx.atomic_json
        original_rename=tx.rename_noreplace
        original_rmtree=shutil.rmtree
        if case in ("uninstall-run-file-gap","uninstall-run-foreign"):
            def gap(path,value,**kw):
                if path==evidence/"receipt.json" and value["phase"]=="REMOVING" and len(value["removed"])==1 and value["intent"] is None:
                    raise OSError("fixture gap")
                return original_atomic(path,value,**kw)
            monkeypatch.setattr(tx,"atomic_json",gap)
        elif case=="uninstall-run-detach-gap":
            def gap(source,target):
                original_rename(source,target)
                if source==root and target==moved:
                    raise OSError("fixture gap")
            monkeypatch.setattr(tx,"rename_noreplace",gap)
        elif case=="uninstall-run-release-gap":
            def gap(path,*,dir_fd):
                quarantined=moved/"releases"/path
                (quarantined/ENV_TEMPLATE).unlink()
                raise OSError("fixture gap")
            gap.avoids_symlink_attacks=True
            monkeypatch.setattr(shutil,"rmtree",gap)
        if case=="uninstall-run-success" or retained:
            result=h.execute_uninstall(**opts)
        else:
            with pytest.raises(OSError,match="fixture gap"):
                h.execute_uninstall(**opts)
            monkeypatch.setattr(tx,"atomic_json",original_atomic)
            monkeypatch.setattr(tx,"rename_noreplace",original_rename)
            monkeypatch.setattr(shutil,"rmtree",original_rmtree)
            status=h.uninstall_status()
            assert status["status"]=="RECOVERY_REQUIRED"
            assert host.uninstall_original_plan(root,SOURCE)==h.plan
            if root.exists():
                with pytest.raises(tx.RecoveryRequired,match="uninstall evidence"):
                    host.committed_install_record(root,state_dir)
            with pytest.raises(tx.RecoveryRequired,match="uninstall receipt changed"):
                h.reconcile_uninstall(expected_receipt_sha256="0"*64,confirm="UNINSTALL")
            if case=="uninstall-run-foreign":
                target=Path(plan["unit_files"][0]["path"])
                target.write_text("operator file")
                with pytest.raises(tx.RecoveryRequired):
                    h.reconcile_uninstall(expected_receipt_sha256=status["receipt_sha256"],confirm="UNINSTALL")
                assert target.read_text()=="operator file"
                return
            result=h.reconcile_uninstall(expected_receipt_sha256=status["receipt_sha256"],confirm="UNINSTALL")
        assert result["status"]=="UNINSTALLED" and not root.exists()
        assert (moved/".install-host.json").read_bytes()==original_host
        assert (moved/upgrade.RECEIPT).read_bytes()==saved
        assert (moved/".install-units.json").read_bytes()==original_units
        assert not list((moved/"releases").iterdir()) and not (moved/"current").is_symlink()
        assert not site.exists() and not list(systemd.iterdir()) and not list(tmpfiles.iterdir())
        assert conf.read_bytes()==before_config and (state_dir/"install-state.json").read_bytes()==before_state
        assert (state_dir/"tls/server.key").read_bytes()==b"server.key"
        assert calls.count("stop")==1 and calls.count("disable")==1
        assert h.uninstall_status()["status"]=="UNINSTALLED"
        assert host.uninstall_original_plan(root,SOURCE)==h.plan
        assert h.reconcile_uninstall(expected_receipt_sha256=result["receipt_sha256"],confirm="UNINSTALL")==result
        if retained:
            # Read-only DB checks use controlled adapters, never the live DB.
            checked_revisions=[]
            def verify_revision(env,rev):
                if case=="uninstall-run-retained-db":
                    raise tx.RecoveryRequired("fixture DB revision differs")
                checked_revisions.append(rev)
            monkeypatch.setattr(host.backup,"verify_restored_revision",verify_revision)
            monkeypatch.setattr(host.backup,"require_no_other_sessions",lambda url:True)
            monkeypatch.setattr(host.backup,"connection_env",lambda url:{"fixture":"read-only"})
            if case=="uninstall-run-retained-config":
                conf.write_text("changed config")
            if case=="uninstall-run-retained-bundle":
                args["active_doc"]=CANDIDATE
            if case=="uninstall-run-retained-purge":
                tx.atomic_json(evidence/purge.RECEIPT,{"fixture":True})
            if case=="uninstall-run-retained-identity":
                retained_identity["database_oid"]=43
            if case.startswith("uninstall-run-retained-stage"):
                from install_reinstall import RECEIPT
                admission=h.plan_retained_reinstall(**args)
                prepared=[]
                def prepare_candidate(path,payload,doc,**trust):
                    assert path==root/"releases"/second_doc["version"]
                    assert payload==active_payload and doc==second_doc and trust=={"fixture":True}
                    candidate_tree(path)
                    prepared.append(path)
                    if case=="uninstall-run-retained-stage-gap":
                        raise OSError("fixture prepare interruption")
                    return {"canonical":{"signature_verified":True}}
                monkeypatch.setattr(host.prepare,"prepare_candidate",prepare_candidate)
                graph_ok=case!="uninstall-run-retained-stage-graph"
                def check_graph(release,config,*,fresh):
                    assert not fresh and release==root/"releases"/second_doc["version"]
                    return {"repo_heads":["head2" if graph_ok else "wrong"],"db_revision_is_head":graph_ok}
                monkeypatch.setattr(host.database,"migration_check",check_graph)
                stage_args=dict(expected_plan_sha256=admission["reinstall_plan_sha256"],confirm="REINSTALL",
                                writers_quiesced=True,active_trust={"fixture":True},**args)
                if case in ("uninstall-run-retained-stage-gap","uninstall-run-retained-stage-graph"):
                    with pytest.raises((OSError,tx.RecoveryRequired)):
                        h.stage_retained_reinstall(**stage_args)
                    status=h.retained_reinstall_status()
                    assert status["status"]=="RECOVERY_REQUIRED"
                    resume=dict(expected_receipt_sha256=status["receipt_sha256"],confirm="REINSTALL",writers_quiesced=True,**args)
                    if case=="uninstall-run-retained-stage-gap":
                        with pytest.raises(tx.RecoveryRequired,match="unverified preparation"):
                            h.reconcile_retained_stage(**resume)
                        assert len(prepared)==1
                        return
                    graph_ok=True
                    status=h.reconcile_retained_stage(**resume)
                else:
                    status=h.stage_retained_reinstall(**stage_args)
                assert status["status"]=="STAGED" and status["activation_authorized"] is False
                assert host.uninstall_original_plan(root,SOURCE,retained_stage=True)==h.plan
                assert not (root/"current").exists() and not list(systemd.iterdir()) and not site.exists()
                assert (moved/".install-host.json").read_bytes()==original_host
                assert conf.read_bytes()==before_config and (state_dir/"install-state.json").read_bytes()==before_state
                assert len(prepared)==1 and (evidence/RECEIPT).exists()
                resume=dict(expected_receipt_sha256=status["receipt_sha256"],confirm="REINSTALL",writers_quiesced=True,**args)
                if case=="uninstall-run-retained-stage-drift":
                    (prepared[0]/ENV_TEMPLATE).write_text("foreign")
                    with pytest.raises(tx.RecoveryRequired):
                        h.reconcile_retained_stage(**resume)
                else:
                    assert h.reconcile_retained_stage(**resume)==status
                if "-activate-" in case:
                    import copy
                    from install_reinstall import RetainedActivation,ACTIVATION,archive_path,PHASES,PRIOR_STATE
                    from types import SimpleNamespace
                    # Concrete file publication and journal readback, with
                    # controlled runtime/package/database adapters only.
                    b=copy.copy(h)
                    b.doc=second_doc
                    b.release=prepared[0]
                    b.payload=active_payload
                    b.plan={**h.plan,"packages":[]}
                    b.trust={"fixture":True}
                    runtime={"staged":False,"active":False,"reloaded":False}
                    effects=[]
                    def stage_units():
                        effects.append("units")
                        svc.stage_files(b.release,root,dedicated=dedicated,systemd=systemd,tmpfiles=tmpfiles)
                        assert tx.switch_current(root,expected=None,target="releases/"+b.release.name)
                        runtime["staged"]=True
                        return True
                    def activate():
                        effects.append("activate")
                        if case=="uninstall-run-retained-stage-activate-unknown":
                            raise OSError("fixture activation interruption")
                        runtime["active"]=True
                        return True
                    def checked(*cmd,**kw):
                        assert cmd==("/usr/bin/systemctl","reload","nginx")
                        runtime["reloaded"]=True
                        effects.append("reload")
                        if case=="uninstall-run-retained-stage-activate-gap":
                            raise OSError("fixture activation interruption")
                        return ""
                    b.checked=checked
                    b.units=SimpleNamespace(stage=stage_units,activate=activate,
                        uninstall_stopped=lambda:runtime["staged"] and not runtime["active"],
                        maintenance_snapshot=lambda:{unit:("inactive" if unit==svc.MIGRATE or not runtime["active"] else "active") for unit in svc.UNITS},
                        state=lambda unit:{"UnitFileState":"enabled" if unit==svc.TARGET else "static",
                            "ActiveState":"inactive" if unit==svc.MIGRATE or not runtime["active"] else "active"})
                    b.reinstall_health=lambda:runtime["active"] and runtime["reloaded"]
                    b.candidate_python=lambda *a,**kw:"fixture site"
                    def package_noop():
                        effects.append("packages-noop")
                        tx.atomic_json(root/".install-packages.json",{"schema_version":2,"status":"APPLIED",
                            "actions":[],"effect_started":False,"before_package_state":{"fixture":1},"after_package_state":{"fixture":1}})
                        return True
                    b.apply_packages=package_noop
                    monkeypatch.setattr(RetainedActivation,"_backend",lambda self,*a:b)
                    monkeypatch.setattr(RetainedActivation,"_admit_ports",lambda *a:None)
                    # Keep the old projection intact until the new epoch
                    # projection phase. Interruption after write is recoverable.
                    write_state=b.install_state
                    def projection(**kw):
                        result=write_state(**kw)
                        if case=="uninstall-run-retained-stage-activate-projection":
                            raise OSError("fixture projection interruption")
                        return result
                    b.install_state=projection
                    archive=archive_path(root,status["receipt_sha256"])
                    opts=dict(expected_receipt_sha256=status["receipt_sha256"],confirm="REINSTALL",
                              writers_quiesced=True,active_trust={"fixture":True},**args)
                    if case=="uninstall-run-retained-stage-activate-stale":
                        opts["expected_receipt_sha256"]="0"*64
                        with pytest.raises(tx.RecoveryRequired):
                            h.activate_retained_reinstall(**opts)
                        assert not effects and not (evidence/ACTIVATION).exists()
                        return
                    if case=="uninstall-run-retained-stage-activate-nginx":
                        b.candidate_python=lambda *a,**kw:"different nginx rendering"
                        with pytest.raises(tx.RecoveryRequired,match="nginx configuration differs"):
                            h.activate_retained_reinstall(**opts)
                        assert not effects and not site.exists()
                        return
                    if case=="uninstall-run-retained-stage-activate-drift":
                        retained_identity["database_oid"]=43
                        with pytest.raises(tx.RecoveryRequired):
                            h.activate_retained_reinstall(**opts)
                        assert not effects and not (evidence/ACTIVATION).exists()
                        return
                    original_rename=tx.rename_noreplace
                    if case=="uninstall-run-retained-stage-activate-archive":
                        def archive_gap(source,target):
                            if source==evidence and target==archive:
                                raise OSError("fixture archive interruption")
                            return original_rename(source,target)
                        monkeypatch.setattr(tx,"rename_noreplace",archive_gap)
                    if case in ("uninstall-run-retained-stage-activate-success","uninstall-run-retained-stage-activate-dedicated"):
                        result=h.activate_retained_reinstall(**opts)
                    else:
                        with pytest.raises(OSError,match="fixture"):
                            h.activate_retained_reinstall(**opts)
                        monkeypatch.setattr(tx,"rename_noreplace",original_rename)
                        pending=h.retained_reinstall_status()
                        assert pending["status"]=="RECOVERY_REQUIRED"
                        with pytest.raises(tx.RecoveryRequired,match="uninstall evidence"):
                            host.committed_install_record(root,state_dir)
                        opts["expected_receipt_sha256"]=pending["receipt_sha256"]
                        if case=="uninstall-run-retained-stage-activate-unknown":
                            before=list(effects)
                            with pytest.raises(tx.RecoveryRequired):
                                h.activate_retained_reinstall(**opts,reconcile=True)
                            assert effects==before and evidence.is_dir()
                            return
                        result=h.activate_retained_reinstall(**opts,reconcile=True)
                    assert result["status"]=="REINSTALLED" and result["database_reused"]
                    assert not evidence.exists() and archive.is_dir()
                    assert effects==["packages-noop","units","activate","reload"]
                    record=host.committed_install_record(root,state_dir)
                    assert record["version"]==second_doc["version"] and record["last_operation"]=="retained-reinstall"
                    assert host.original_install_plan(root,state_dir)==b.plan
                    journal=tx.read_json(root/".install-transaction.json")
                    assert journal["operation"]=="retained-reinstall" and [p["name"] for p in journal["phases"]]==list(PHASES)
                    assert (archive/PRIOR_STATE).read_bytes()==before_state
                    assert (archive/"retained-root"/".install-host.json").read_bytes()==original_host
                    assert conf.read_bytes()==before_config and (state_dir/"tls/server.key").read_bytes()==b"server.key"
                    assert b.reinstall_admission()["status"]=="ALREADY_INSTALLED"
                    history=b.upgrade_version_history()
                    assert len(history["versions"])==1 and history["versions"][0]["version"]==second_doc["version"]
                    next_plan=b.plan_uninstall()
                    assert next_plan["active_artifact"]==second_doc and next_plan["retained_database"]==retained_identity
                    assert archive.is_dir()
                    # The current epoch must refuse if the archived proof is changed.
                    (archive/PRIOR_STATE).write_text("foreign")
                    with pytest.raises(tx.RecoveryRequired,match="prior projection"):
                        host.committed_install_record(root,state_dir)
                return
            if case=="uninstall-run-retained-plan":
                admission=h.plan_retained_reinstall(**args)
                assert admission==h.plan_retained_reinstall(**args)
                assert admission["active"]==second_doc and admission["revision"]=="head2"
                assert admission["no_fresh_database"] and admission["no_seed"] and admission["no_secret_rotation"]
                assert admission["execution_authorized"] is False
                assert checked_revisions==["head2","head2"]
            else:
                with pytest.raises(tx.RecoveryRequired):
                    h.plan_retained_reinstall(**args)
            assert not root.exists() and (moved/".install-host.json").read_bytes()==original_host
        return
    if case.startswith("uninstall-plan"):
        h.database_url="postgresql://fixture@localhost/fixture"
        args=dict(active_payload=active_payload,active_doc=active_doc,active_workspace=tmp_path)
        before={str(path):path.read_bytes() for path in root.glob(".install*.json")}
        if case=="uninstall-plan-foreign-root":
            (root/"operator-file").write_text("keep")
        elif case=="uninstall-plan-foreign-release":
            (root/"releases"/"9.9.9").mkdir()
        elif case=="uninstall-plan-release-drift":
            (old/ENV_TEMPLATE).write_text("changed")
        elif case=="uninstall-plan-unit-drift":
            (systemd/svc.API).write_text("changed")
        if case!="uninstall-plan":
            with pytest.raises(tx.RecoveryRequired):
                h.plan_uninstall(**args)
        else:
            plan=h.plan_uninstall(**args)
            assert plan==h.plan_uninstall(**args)
            assert plan["active_version"]==second.name
            assert plan["current"]=="releases/"+second.name
            assert {row["version"] for row in plan["releases"]}=={old.name,new.name,second.name}
            assert plan["keep_database"] and plan["keep_os_packages"] and plan["keep_service_account"]
            assert not plan["purge"] and str(state_dir) in plan["keep_paths"]
            assert plan["uninstall_plan_sha256"]==upgrade.digest({k:v for k,v in plan.items() if k!="uninstall_plan_sha256"})
            unit=next(row for row in plan["unit_files"] if row["path"]==str(systemd/svc.API))
            assert unit["identity"]==host.identity(systemd/svc.API)
            assert unit["sha256"]==host.packages.digest(systemd/svc.API)
        assert before=={str(path):path.read_bytes() for path in root.glob(".install*.json")}
        assert all(path.is_dir() for path in (old,new,second))
        assert (root/"current").is_symlink()
        return
    if case.startswith("retention-"):
        last=candidate_tree(root/"releases"/last_doc["version"])
        host.prepare.seal_release(last)
        with tx.exclusive(root):
            source,staged=upgrade.begin_successor(root,original,last_doc,expected_previous=terminal)
            terminal=commit_transition(source,staged,second,last,"head3")
        active=last
        h.database_url="postgresql://fixture@localhost/fixture"
        args=dict(active_payload=active_payload,active_doc=last_doc,active_workspace=tmp_path,
                  expected_history_sha256=upgrade.digest(terminal))
        if case=="retention-stale":
            with pytest.raises(tx.RecoveryRequired,match="retention history changed"):
                h.archive_retention_evidence(**{**args,"expected_history_sha256":"0"*64})
            assert not list(root.glob(".install-release-seal-*.jsonl"))
            return
        before=(root/upgrade.RECEIPT).read_bytes()
        result=h.archive_retention_evidence(**args)
        assert result["status"]=="EVIDENCE_ARCHIVED"
        assert result["keep"]==[last_doc,second_doc,CANDIDATE]
        assert result["archived"]==[{**upgrade.release_identity(SOURCE["version"],SOURCE["artifact_sha256"]),
            "identity":host.identity(old),"tree_sha256":seal(old)}]
        assert h.archive_retention_evidence(**args)==result
        assert all(tree.is_dir() for tree in (old,new,second,last))
        assert tx.current_target(root)=="releases/"+last.name
        assert (root/upgrade.RECEIPT).read_bytes()==before
        assert h.receipt.read_bytes()==original_host
        assert h.active_upgrade_record()["candidate"]==last_doc
        if case=="retention-evidence":
            return
        if case in ("retention-execute","retention-interrupted","retention-foreign","retention-unconfirmed"):
            foreign=root/"releases"/"9.9.9"
            foreign.mkdir()
            (foreign/"operator-file").write_text("untouched")
            if case=="retention-unconfirmed":
                with pytest.raises(ValueError,match="PRUNE confirmation"):
                    h.execute_release_retention(**args,confirm="UPGRADE")
                assert old.is_dir() and (root/upgrade.RECEIPT).read_bytes()==before
                return
            if case!="retention-execute":
                original_rmtree=shutil.rmtree
                def interrupted(path,*,dir_fd):
                    assert path.startswith(".retired-"+old.name+"-")
                    quarantined=root/"releases"/path
                    (quarantined/ENV_TEMPLATE).unlink()
                    if case=="retention-foreign":
                        (quarantined/"foreign").write_bytes(b"foreign")
                    raise OSError("fixture interruption during removal")
                interrupted.avoids_symlink_attacks=True
                monkeypatch.setattr(shutil,"rmtree",interrupted)
                with pytest.raises(OSError,match="fixture interruption"):
                    h.execute_release_retention(**args,confirm="PRUNE")
                monkeypatch.setattr(shutil,"rmtree",original_rmtree)
                assert not old.exists()
                pending=upgrade.read_chain(root,original)[-1]
                assert pending["execution"]["maintenance"]["retention"]["status"]=="REMOVING"
                with pytest.raises(tx.RecoveryRequired,match="maintenance requires reconciliation"):
                    h.active_upgrade_record()
                with pytest.raises(tx.RecoveryRequired,match="retention history changed"):
                    h.execute_release_retention(**args,confirm="PRUNE",reconcile=True)
                resume={**args,"expected_history_sha256":upgrade.digest(pending)}
                if case=="retention-foreign":
                    with pytest.raises(tx.RecoveryRequired,match="historical release seal archive invalid"):
                        h.execute_release_retention(**resume,confirm="PRUNE",reconcile=True)
                    assert (root/"releases"/(".retired-"+old.name+"-"+result["archived"][0]["tree_sha256"])/"foreign").read_bytes()==b"foreign"
                    assert upgrade.read_chain(root,original)[-1]==pending
                    return
                completed=h.execute_release_retention(**resume,confirm="PRUNE",reconcile=True)
            else:
                completed=h.execute_release_retention(**args,confirm="PRUNE")
            assert completed["status"]=="RETIRED" and completed["retired"]==result["archived"]
            assert not old.exists() and not list((root/"releases").glob(".retired-*"))
            assert all(tree.is_dir() for tree in (new,second,last))
            assert (foreign/"operator-file").read_text()=="untouched"
            uninstall_args={k:v for k,v in args.items() if k!="expected_history_sha256"}
            with pytest.raises(tx.RecoveryRequired,match="uninstall release inventory"):
                h.plan_uninstall(**uninstall_args)
            # Remove only the fixture-created unowned sentinel, then verify
            # the retired original is excluded while its seal remains bound.
            (foreign/"operator-file").unlink()
            foreign.rmdir()
            uninstall=h.plan_uninstall(**uninstall_args)
            assert {row["version"] for row in uninstall["releases"]}=={new.name,second.name,last.name}
            assert host.archived_release_seal_path(root,result["archived"][0]["tree_sha256"]).name in {
                row["name"] for row in uninstall["root_inventory"]}
            assert h.active_upgrade_record()["candidate"]==last_doc
            assert h.reinstall_admission(candidate_payload=active_payload,candidate_doc=last_doc,
                candidate_workspace=tmp_path)["status"]=="ALREADY_INSTALLED"
            assert h.upgrade_version_history()["retired"]==result["archived"]
            assert h.receipt.read_bytes()==original_host
            assert (root/".install-units.json").read_bytes()==original_units
            retry={**args,"expected_history_sha256":completed["history_sha256"]}
            assert h.execute_release_retention(**retry,confirm="PRUNE")["status"]=="NOOP"
            assert h.archive_retention_evidence(**retry)["archived"]==[]
            return
        if case=="retention-archive-only":
            shutil.rmtree(old)
            with pytest.raises(tx.RecoveryRequired,match="missing release without verified retirement"):
                h.active_upgrade_record()
            return
        archived=result["archived"]
        if case=="retention-keep":
            archived=[{**CANDIDATE,"identity":host.identity(new),"tree_sha256":seal(new)}]
        elif case=="retention-wrong-identity":
            archived=[{**archived[0],"identity":{**archived[0]["identity"],"inode":archived[0]["identity"]["inode"]+1}}]
        with tx.exclusive(root):
            ctx=h._maintenance_context(root,"restore",active_payload=active_payload,
                active_doc=last_doc,active_workspace=tmp_path,allow_pending=False)
            mark=dict(status="REMOVING" if case=="retention-pending" else "VERIFIED",releases=archived)
            if case=="retention-keep":
                with pytest.raises(tx.RecoveryRequired,match="outside historical retention policy"):
                    h._maintenance_mark(ctx,"retention",mark)
                assert (root/upgrade.RECEIPT).read_bytes()==before
                return
            h._maintenance_mark(ctx,"retention",mark)
        # Only test-owned fixture trees are removed. This exercises the
        # reader's contract independently of the future cleanup executor.
        shutil.rmtree(old)
        if case=="retention-pending":
            with pytest.raises(tx.RecoveryRequired,match="maintenance requires reconciliation"):
                h.active_upgrade_record()
            return
        if case=="retention-tampered":
            path=host.archived_release_seal_path(root,archived[0]["tree_sha256"])
            path.write_bytes(path.read_bytes()+b"[]\n")
            with pytest.raises(tx.RecoveryRequired,match="historical release seal archive invalid"):
                h.active_upgrade_record()
            return
        if case=="retention-wrong-identity":
            with pytest.raises(tx.RecoveryRequired,match="missing release without verified retirement"):
                h.active_upgrade_record()
            return
        if case=="retention-missing-active":
            shutil.rmtree(last)
            with pytest.raises(tx.RecoveryRequired,match="missing release without verified retirement"):
                h.active_upgrade_record()
            return
        if case=="retention-reappeared":
            old.mkdir()
            with pytest.raises(tx.RecoveryRequired,match="verified retired release reappeared"):
                h.active_upgrade_record()
            return
        assert h.active_upgrade_record()["candidate"]==last_doc
        assert h.reinstall_admission(candidate_payload=active_payload,candidate_doc=last_doc,
            candidate_workspace=tmp_path)["status"]=="ALREADY_INSTALLED"
        assert h.receipt.read_bytes()==original_host
        assert (root/".install-units.json").read_bytes()==original_units
        with tx.exclusive(root):
            chain=upgrade.read_chain(root,original)
            assert upgrade.retired_releases(original,chain)=={old.name:archived[0]}
            target,_=h.history_resource_projection(h.read(),chain[:1])
            assert target==new
            with pytest.raises(tx.RecoveryRequired,match="projected active or rollback release"):
                h.history_resource_projection(h.read(),[])
            next_doc={"version":"1.13.0","artifact_sha256":"3"*64}
            next_source,staged=upgrade.begin_successor(root,original,next_doc,expected_previous=chain[-1])
            assert next_source["version"]==last.name
            assert h.history_resource_projection(h.read(),upgrade.read_chain(root,original))[0]==last
        return
    if case.startswith(("reconcile-first-recovery-","recovery-linked-")):
        from install_backup import private_directory,put,config_tar,fingerprint
        h.database_url="postgresql://fixture@localhost/fixture"
        h.units.maintenance_stopped=lambda:True
        h.units.maintenance_snapshot=lambda **kw:{"fixture":"inactive"}
        row=terminal
        identity=row["execution"]["backup_receipt"]["database_before"]
        live_identity=identity
        monkeypatch.setattr(host.backup,"external_rollback_identity",lambda url:
            {**identity,"database_oid":43} if case.endswith("-identity") else identity)
        if dedicated:
            h.dedicated_restore_endpoint=lambda url:{"fixture":True}
            monkeypatch.setattr(db,"dedicated_restore_identity",lambda **kw:live_identity)
        monkeypatch.setattr(host.backup,"require_no_other_sessions",lambda url:not case.endswith("-writers"))
        def existing(release,config,observed):
            assert release==active
            if observed!=revision: raise RuntimeError("not current revision")
            return row["candidate_head"]
        monkeypatch.setattr(db,"pre_upgrade_existing",existing)
        calls=[]
        def capture(release,folder,**kw):
            calls.append("capture")
            assert release==active and kw["revision"]==revision
            assert kw["revalidate"]()
            name="gdc-postgres-20261216T000003Z.dump"
            cfg=name.removesuffix(".dump")+".config.tar"
            with private_directory(folder) as directory:
                data=b"PGDMPfixture"
                put(directory,name,data)
                put(directory,name+".sha256",f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode())
                config_tar(directory,cfg,{"etc/datarelay-control/datarelay-control.env":kw["config_files"][str(conf).lstrip("/")],
                    "var/lib/datarelay-control/tls/server.crt":kw["config_files"][str(state_dir/"tls/server.crt").lstrip("/")],
                    "var/lib/datarelay-control/tls/server.key":kw["config_files"][str(state_dir/"tls/server.key").lstrip("/")]})
                archive={"schema_version":1,"kind":"native_postgres_backup","version":kw["version"],
                    "artifact_sha256":kw["artifact_sha256"],"mode":kw["mode"],"revision":kw["revision"],
                    "dump":fingerprint(directory,name),"config":fingerprint(directory,cfg)}
                put(directory,name+".native.json",(json.dumps(archive)+"\n").encode())
            return archive
        monkeypatch.setattr(host.backup,"create_backup",capture)
        expected=upgrade.digest(row)
        plan=h.plan_uncertain_upgrade_recovery(expected_receipt_sha256=expected)
        kwargs=dict(expected_receipt_sha256=expected,expected_plan_sha256=plan["recovery_plan_sha256"],
            confirm="RECOVER",writers_quiesced=True)
        if case.startswith("recovery-linked-"):
            kwargs.update(active_payload=active_payload,active_doc=CANDIDATE,active_workspace=tmp_path)
        if combined:
            assert pkg_calls==["apt"] and pkg_state==pkg_after
            assert upgrade.verify_transition_packages(root,row,live=True)
            if case.endswith("-drift"):
                pkg_state={**pkg_after,"status_sha256":"4"*64}
            if case.endswith("-incompatible"):
                monkeypatch.setattr(host.packages.planner,"plan",lambda *a,**kw:{"install_actions":pkg_actions})
            if case.endswith(("-drift","-incompatible")):
                with pytest.raises(tx.RecoveryRequired,match="package"):
                    h.prepare_uncertain_upgrade_recovery(active_payload,active_doc,tmp_path,**kwargs)
                assert not calls and pkg_calls==["apt"]
                assert upgrade.read_chain(root,original)[-1]==row
                return
        if case.endswith(("-success","-nonempty")):
            result=h.prepare_uncertain_upgrade_recovery(active_payload,active_doc,tmp_path,**kwargs)
            assert result["status"]=="AWAITING_EXPLICIT_RESTORE" and calls==["capture"]
            assert upgrade.read_chain(root,original)[-1]["execution"]["recovery"]["status"]=="BACKED_UP"
            with pytest.raises(tx.RecoveryRequired):
                h.prepare_uncertain_upgrade_recovery(active_payload,active_doc,tmp_path,**kwargs)
            assert calls==["capture"]
            empty=not dedicated and not case.endswith("-nonempty")
            def check_empty(env):
                if not empty: raise tx.RecoveryRequired("fixture target not empty")
            monkeypatch.setattr(host.backup,"connection_env",lambda url:{"DATABASE_URL":url})
            monkeypatch.setattr(host.backup,"require_empty_target",check_empty)
            def recreate(**kw):
                nonlocal live_identity,empty
                assert dedicated and kw["expected"]==identity and kw["confirm"]=="RESTORE"
                calls.append("recreate")
                live_identity={**identity,"database_oid":43}
                empty=True
                return live_identity
            monkeypatch.setattr(db,"recreate_dedicated_database",recreate)
            def restore(directory,name,**kw):
                nonlocal revision,empty
                assert empty and kw["confirm"]=="RESTORE"
                assert name==host.backup.verify_backup(directory,name,mode=kw["mode"])["dump"]["name"]
                calls.append("restore")
                revision=row["source_revision"]
                empty=False
                return kw["expected_receipt"]
            monkeypatch.setattr(host.backup,"restore_empty_archive",restore)
            restore_kwargs={k:v for k,v in kwargs.items() if k not in ("expected_plan_sha256","confirm","expected_receipt_sha256")}
            if case.endswith("-nonempty"):
                with pytest.raises(tx.RecoveryRequired):
                    h.restore_uncertain_upgrade_database(active_payload,active_doc,tmp_path,
                        expected_receipt_sha256=result["receipt_sha256"],confirm="RESTORE",**restore_kwargs)
                assert calls==["capture"]
                assert upgrade.read_chain(root,original)[-1]["execution"]["recovery"]["status"]=="BACKED_UP"
                assert h.receipt.read_bytes()==original_host
                return
            restored=h.restore_uncertain_upgrade_database(active_payload,active_doc,tmp_path,
                expected_receipt_sha256=result["receipt_sha256"],confirm="RESTORE",**restore_kwargs)
            assert restored["status"]=="AWAITING_RESOURCE_RECOVERY"
            expected_calls=["capture","recreate","restore"] if dedicated else ["capture","restore"]
            assert calls==expected_calls
            assert restored["restore"]["database_identity"]==live_identity
            assert upgrade.read_chain(root,original)[-1]["execution"]["recovery"]["status"]=="RESTORED"
            with pytest.raises(tx.RecoveryRequired):
                h.restore_uncertain_upgrade_database(active_payload,active_doc,tmp_path,
                    expected_receipt_sha256=restored["receipt_sha256"],confirm="RESTORE",**restore_kwargs)
            assert calls==expected_calls
            # Real fixture-owned files and current pointer reverse; only service/DB effects are substituted.
            source_release=new if case.startswith("recovery-linked-") else old
            source_bundle={"candidate_payload":active_payload,"candidate_doc":CANDIDATE,"candidate_workspace":tmp_path} if source_release==new else {}
            running=False
            def reload_units():
                assert not running
                calls.append("reload")
                return True
            def resume():
                nonlocal running
                assert tx.current_target(root)=="releases/"+source_release.name
                calls.append("start")
                running=True
                return True
            h.units.reload_upgrade_units=reload_units
            h.units.resume_after_restore=resume
            h.units.maintenance_snapshot=lambda **kw:{"fixture":"active" if running else "inactive"}
            h.units.maintenance_stopped=lambda:not running
            h.units.state=lambda name:{"UnitFileState":"enabled","ActiveState":"inactive" if name==svc.MIGRATE or not running else "active"}
            monkeypatch.setattr(db,"migration_check",lambda release,config,*,fresh:
                {"repo_heads":[revision],"db_revision_is_head":True} if release==source_release else pytest.fail("incorrect recovered release"))
            complete_kwargs=dict(expected_receipt_sha256=restored["receipt_sha256"],confirm="RECOVER",**restore_kwargs)
            if case=="reconcile-first-recovery-reverse-success":
                h.units.reload_upgrade_units=lambda:False
                with pytest.raises(tx.RecoveryRequired):
                    h.complete_uncertain_upgrade_recovery(active_payload,active_doc,tmp_path,**complete_kwargs)
                latest=upgrade.read_chain(root,original)[-1]
                assert latest["execution"]["recovery"]["status"]=="REVERSING"
                assert latest["status"]=="RECOVERY_REQUIRED" and not running
                with pytest.raises(tx.RecoveryRequired):
                    h.complete_uncertain_upgrade_recovery(active_payload,active_doc,tmp_path,
                        **{**complete_kwargs,"expected_receipt_sha256":upgrade.digest(latest)})
                with pytest.raises(tx.RecoveryRequired):
                    h.reconcile_uncertain_upgrade_recovery(active_payload,active_doc,tmp_path,
                        expected_receipt_sha256=upgrade.digest(latest),confirm="RECOVER")
                assert calls==expected_calls
                assert h.reinstall_admission(**source_bundle)["status"]=="RECOVERY_REQUIRED"
                return
            if case=="reconcile-first-recovery-health-success":
                h.reinstall_health=lambda:False
                with pytest.raises(tx.RecoveryRequired):
                    h.complete_uncertain_upgrade_recovery(active_payload,active_doc,tmp_path,**complete_kwargs)
                pending=upgrade.read_chain(root,original)[-1]
                assert running and pending["execution"]["recovery"]["status"]=="ACTIVATING"
                with pytest.raises(tx.RecoveryRequired):
                    h.reconcile_uncertain_upgrade_recovery(active_payload,active_doc,tmp_path,
                        expected_receipt_sha256=upgrade.digest(pending),confirm="RECOVER")
                h.reinstall_health=lambda:True
                completed=h.reconcile_uncertain_upgrade_recovery(active_payload,active_doc,tmp_path,
                    expected_receipt_sha256=upgrade.digest(pending),confirm="RECOVER")
            else:
                completed=h.complete_uncertain_upgrade_recovery(active_payload,active_doc,tmp_path,**complete_kwargs)
            assert completed["status"]=="RECOVERED" and running
            latest=upgrade.read_chain(root,original)[-1]
            assert latest["status"]=="ROLLED_BACK" and latest["execution"]["recovery"]["status"]=="COMPLETE"
            assert latest["execution"]["migration_possible"] is True
            assert latest["execution"]["activation_possible"] is (not case.endswith("-migration-success"))
            if combined:
                assert pkg_calls==["apt"] and pkg_state==pkg_after
                assert latest["execution"]["package_transition"]==row["execution"]["package_transition"]
                assert upgrade.verify_transition_packages(root,latest,live=True)
            assert upgrade.verified_upgrade_reversal(latest)
            assert completed["receipt_sha256"]==upgrade.digest(latest)
            assert calls==expected_calls+["reload","start"]
            assert tx.current_target(root)=="releases/"+source_release.name
            assert h.reinstall_admission(**source_bundle)["status"]=="ALREADY_INSTALLED"
            assert h.receipt.read_bytes()==original_host
            assert (root/".install-units.json").read_bytes()==original_units
            with pytest.raises(tx.RecoveryRequired):
                h.complete_uncertain_upgrade_recovery(active_payload,active_doc,tmp_path,
                    expected_receipt_sha256=completed["receipt_sha256"],confirm="RECOVER",**restore_kwargs)
            assert calls==expected_calls+["reload","start"]
            chain=upgrade.read_chain(root,original)
            record=original
            for prior in chain[:-1]:
                record=upgrade.terminal_source(record,prior)
            changed={**latest,"execution":{**latest["execution"],"migration_possible":False}}
            with pytest.raises(tx.RecoveryRequired):
                upgrade.validate_binding(changed,record)
            changed={**latest,"execution":{**latest["execution"],"recovery":{
                **latest["execution"]["recovery"],"completion":{**latest["execution"]["recovery"]["completion"],"resources_sha256":"0"*64}}}}
            with pytest.raises(tx.RecoveryRequired):
                upgrade.validate_binding(changed,record)
            with tx.exclusive(root):
                next_source,staged=upgrade.begin_successor(root,original,last_doc,expected_previous=latest)
                assert next_source["version"]==source_release.name
                assert upgrade.read_chain(root,original)[-2]==latest
                assert staged["previous_sha256"]==upgrade.digest(latest)
            return
        else:
            with pytest.raises(tx.RecoveryRequired):
                h.prepare_uncertain_upgrade_recovery(active_payload,active_doc,tmp_path,**kwargs)
            assert not calls and (root/upgrade.RECEIPT).read_bytes()==saved
        assert h.receipt.read_bytes()==original_host
        assert (root/".install-units.json").read_bytes()==original_units
        assert tx.current_target(root)=="releases/"+active.name
        return
    if case.startswith("reconcile-first-"):
        h.database_url="postgresql://fixture@localhost/fixture"
        assert h.reinstall_admission(candidate_payload=active_payload,candidate_doc=CANDIDATE,
            candidate_workspace=tmp_path)["status"]=="RECOVERY_REQUIRED"
        expected=upgrade.digest(first)
        assert first["phase"]=={"reconcile-first-running":"ACTIVATING",
            "reconcile-first-verify":"VERIFYING","reconcile-first-commit":"COMMITTING"}[case]
        assert h.reconcile_upgrade(active_payload,CANDIDATE,tmp_path,confirm="UPGRADE",
            expected_receipt_sha256=expected)==0
        assert h.reconcile_upgrade(active_payload,CANDIDATE,tmp_path,confirm="UPGRADE",
            expected_receipt_sha256=expected)==0
        assert h.active_upgrade_record()["candidate"]==CANDIDATE
        assert h.receipt.read_bytes()==original_host
        assert (root/".install-units.json").read_bytes()==original_units
        with tx.exclusive(root):
            latest=upgrade.read_chain(root,original)[-1]
            altered={**latest,"execution":{**latest["execution"],"reconciliation":{
                **latest["execution"]["reconciliation"],"receipt_sha256":"0"*64}}}
            with pytest.raises(tx.RecoveryRequired):
                upgrade.write(root,original,altered)
            assert upgrade.read_chain(root,original)[-1]==latest
        return
    if case=="config-drift": conf.write_bytes(b"foreign config")
    if case=="unit-drift": (systemd/svc.API).write_bytes(b"foreign unit")
    if case=="foreign-inode":
        unit=systemd/svc.API
        copy=systemd/"copy"
        copy.write_bytes(unit.read_bytes())
        copy.chmod(0o644)
        copy.replace(unit)
    if case=="historical-seal":
        (new/ENV_TEMPLATE).write_text("changed historical tree")
    if case=="missing-archive":
        upgrade.history_path(root,upgrade.digest(first)).unlink()
    if case=="wrong-payload":
        (active_payload/"SHA256SUMS").write_text("changed")
    args={"candidate_payload":active_payload,"candidate_doc":SOURCE if case=="wrong-bundle" else active_doc,
        "candidate_workspace":tmp_path}
    if case=="repair-first-reversed":
        args={}
    if case.startswith("rollback-plan-"):
        h.database_url=("postgresql://datarelay_control:fixture@127.0.0.1:55433/datarelay_control"
                        if dedicated else "postgresql://fixture@localhost/fixture")
        dba=case.startswith("rollback-plan-host-dba-")
        db_identity={"system_identifier":"12345","database_oid":100,"sessions":0}
        if dba:
            h.database_url="postgresql://fixture:fixture@127.0.0.1:55439/fixture"
            db_identity={"system_identifier":"12345","database_oid":100,"database":"fixture","role":"fixture",
                "server_address":"127.0.0.1","port":55439,"version":160005,"primary":True}
            monkeypatch.setattr(host.backup,"external_rollback_identity",lambda url:dict(db_identity))
        if dedicated:
            monkeypatch.setattr(db,"dedicated_restore_identity",lambda **kw:dict(db_identity))
        values={"DATABASE_URL":h.database_url,"ENCRYPTION_KEY":"fixture-key","GDC_PROTECTION_HASH_SALT":"fixture-salt"}
        real_bootstrap=db.bootstrap_module
        monkeypatch.setattr(db,"read_config",lambda *a:values)
        monkeypatch.setattr(db,"bootstrap_module",lambda *a:SimpleNamespace(parse_native_env=lambda text:
            {**values,"ENCRYPTION_KEY":"changed"} if case=="rollback-plan-config-drift" else values))
        opts={"active_payload":active_payload,"active_doc":active_doc,"active_workspace":tmp_path}
        if case in ("rollback-plan-after-repair","rollback-plan-run-after-repair"):
            (systemd/svc.API).unlink()
            assert h.repair_unit_files(**opts)["files_restored"]==1
            saved=(root/upgrade.RECEIPT).read_bytes()
        choose_original=case in ("rollback-plan-older","rollback-plan-after-reversal","rollback-plan-run-older","rollback-plan-host-older")
        selected=first if choose_original else upgrade.read_chain(root,original)[-1]
        if case in ("rollback-plan-older","rollback-plan-run-older","rollback-plan-host-older"):
            opts["receipt_name"]=first["execution"]["backup_receipt"]["name"]
        elif case=="rollback-plan-foreign":
            opts["receipt_name"]="foreign.json"
        if not choose_original:
            opts.update(target_payload=active_payload,target_doc=CANDIDATE,target_workspace=tmp_path)
        if case=="rollback-plan-target-drift":
            opts["target_doc"]=SOURCE
        if case=="rollback-plan-archive-drift":
            (state_dir/"backups/gdc-postgres-20261216T000002Z.dump").write_bytes(b"changed")
        if case=="rollback-plan-receipt-drift":
            # Valid JSON with unchanged semantic fields but changed bytes.
            path=state_dir/"backups"/selected["execution"]["backup_receipt"]["name"]
            path.write_bytes(path.read_bytes()+b" ")
        def compatible(release,config,rev):
            assert release==(old if choose_original else new)
            assert rev==selected["source_revision"]
            return "wrong" if case=="rollback-plan-graph-drift" else rev
        monkeypatch.setattr(db,"compatible_revision",compatible)
        if case in ("rollback-plan-foreign","rollback-plan-archive-drift","rollback-plan-receipt-drift",
                    "rollback-plan-target-drift","rollback-plan-graph-drift","rollback-plan-config-drift","rollback-plan-pending"):
            with pytest.raises((tx.RecoveryRequired,ValueError)):
                h.plan_rollback(**opts)
        else:
            result=h.plan_rollback(external_dba=dba,**opts)
            assert result==h.plan_rollback(external_dba=dba,**opts)
            assert result["source"]==active_doc and result["target"]==selected["source"]
            assert result["target_revision"]==selected["source_revision"]
            assert result["current_history_sha256"]==upgrade.digest(upgrade.read_chain(root,original)[-1])
            assert result["selected_transition_sha256"]==upgrade.digest(selected)
            assert result["rollback_plan_sha256"]==upgrade.digest({k:v for k,v in result.items() if k!="rollback_plan_sha256"})
            assert result["requires_confirmation"]=="ROLLBACK" and result["external_empty_target_required"] is (not dedicated)
            assert "fixture-key" not in json.dumps(result) and h.database_url not in json.dumps(result)
            if case.startswith("rollback-plan-host-"):
                target=old if choose_original else new
                target_doc=selected["source"]
                target_revision=selected["source_revision"]
                calls=[]
                running=True
                empty=False
                def unit_state(name):
                    return {"UnitFileState":"enabled",
                        "ActiveState":"active" if running and name!=svc.MIGRATE else "inactive"}
                def stop():
                    nonlocal running
                    calls.append("stop")
                    running=False
                    return True
                def resume():
                    nonlocal running
                    calls.append("activate")
                    running=True
                    return True
                def reload():
                    calls.append("reload")
                    return not running
                h.units=SimpleNamespace(state=unit_state,maintenance_snapshot=lambda:{name:unit_state(name) for name in svc.UNITS},
                    maintenance_stopped=lambda:not running,quiesce_for_restore=stop,
                    resume_after_restore=resume,reload_upgrade_units=reload)
                h.reinstall_health=lambda:running and not (case in ("rollback-plan-host-reconcile","rollback-plan-host-reconcile-drift",
                        "rollback-plan-host-directory-drift","rollback-plan-host-source-drift","rollback-plan-host-dba-reconcile") and "activate" in calls)
                monkeypatch.setattr(host.backup,"require_no_other_sessions",lambda url:not running)
                def empty_check(env):
                    if not empty:
                        raise tx.RecoveryRequired("fixture target not empty")
                    return {"database":"fixture","role":"fixture"}
                if dba:
                    monkeypatch.setattr(host.backup,"require_empty_target",empty_check)
                monkeypatch.setattr(db,"migrate_restored",lambda *a,**kw:pytest.fail("downgrade migration forbidden"))
                def current_event():
                    return tx.read_json(root/upgrade.RECEIPT)
                def capture(release,folder,**kw):
                    assert not running and release==active and current_event()["phase"]=="BACKING_UP"
                    assert kw["revalidate"]() and kw["revision"]==revision
                    calls.append("backup")
                    name="gdc-postgres-20261216T000003Z.dump"
                    cfg=name.removesuffix(".dump")+".config.tar"
                    with host.backup.private_directory(folder) as directory:
                        data=b"PGDMPsafety-fixture"
                        host.backup.put(directory,name,data)
                        host.backup.put(directory,name+".sha256",
                            f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode())
                        host.backup.config_tar(directory,cfg,{
                            "etc/datarelay-control/datarelay-control.env":kw["config_files"][str(conf).lstrip("/")],
                            "var/lib/datarelay-control/tls/server.crt":kw["config_files"][str(state_dir/"tls/server.crt").lstrip("/")],
                            "var/lib/datarelay-control/tls/server.key":kw["config_files"][str(state_dir/"tls/server.key").lstrip("/")]})
                        row={"schema_version":1,"kind":"native_postgres_backup",**active_doc,
                            "mode":plan["mode"],"revision":revision,"dump":host.backup.fingerprint(directory,name),
                            "config":host.backup.fingerprint(directory,cfg)}
                        host.backup.put(directory,name+".native.json",(json.dumps(row)+"\n").encode())
                    if case=="rollback-plan-host-archive-drift":
                        (folder/result["archive"]["dump"]["name"]).write_bytes(b"foreign")
                    return row
                monkeypatch.setattr(host.backup,"create_backup",capture)
                def recreate(**kw):
                    assert not dba, "external DB recreation forbidden"
                    assert not running and kw["expected"]==db_identity and kw["confirm"]=="RESTORE"
                    event=current_event()
                    assert event["phase"]=="RESTORING" and event["execution"]["restore_possible"] is True
                    assert event["execution"]["backup_receipt"]["database_before"]==db_identity
                    calls.append("recreate")
                    if case=="rollback-plan-host-recreate-error":
                        raise RuntimeError("fixture recreation uncertainty")
                    db_identity["database_oid"]=101
                    return dict(db_identity)
                monkeypatch.setattr(db,"recreate_dedicated_database",recreate)
                def restore(directory,name,**kw):
                    nonlocal revision,active
                    assert not running
                    if dba:
                        assert empty and current_event()["execution"]["external_empty_verified"]["database_identity"]==db_identity
                        assert "database_after" not in current_event()["execution"]
                    else:
                        assert current_event()["execution"]["database_after"]==db_identity
                    assert kw["expected_receipt"]==result["archive"] and kw["confirm"]=="RESTORE"
                    assert host.backup.verify_backup(directory,name,mode=plan["mode"])==result["archive"]
                    calls.append("restore")
                    if case=="rollback-plan-host-dba-uncertain":
                        raise RuntimeError("fixture uncertain restore")
                    revision=target_revision
                    active=target
                    if case=="rollback-plan-host-db-drift":
                        db_identity["database_oid"]=102
                    if case=="rollback-plan-host-safety-drift":
                        (state_dir/"backups/gdc-postgres-20261216T000003Z.dump").write_bytes(b"foreign")
                    return result["archive"]
                monkeypatch.setattr(host.backup,"restore_empty_archive",restore)
                if case in ("rollback-plan-host-stale","rollback-plan-host-unconfirmed","rollback-plan-host-external"):
                    with pytest.raises((ValueError,tx.RecoveryRequired)):
                        h.execute_rollback(expected_plan_sha256="0"*64 if case=="rollback-plan-host-stale" else result["rollback_plan_sha256"],
                            confirm="" if case=="rollback-plan-host-unconfirmed" else "ROLLBACK",writers_quiesced=True,**opts)
                    assert not calls and (root/upgrade.RECEIPT).read_bytes()==saved
                    return
                if dba:
                    handoff=h.prepare_external_rollback(expected_plan_sha256=result["rollback_plan_sha256"],
                        confirm="ROLLBACK",writers_quiesced=True,**opts)
                    row=current_event()
                    assert handoff["status"]=="AWAITING_DBA" and handoff["receipt_sha256"]==upgrade.digest(row)
                    assert row["phase"]=="BACKED_UP" and calls==["stop","backup"] and not running
                    assert tx.current_target(root)=="releases/"+active.name
                    assert h.reinstall_admission(**args)["status"]=="RECOVERY_REQUIRED"
                    resume_opts={k:v for k,v in opts.items() if k!="receipt_name"}
                    with pytest.raises(tx.RecoveryRequired):
                        h.prepare_external_rollback(expected_plan_sha256=result["rollback_plan_sha256"],
                            confirm="ROLLBACK",writers_quiesced=True,**opts)
                    if case!="rollback-plan-host-dba-nonempty":
                        empty=True
                    expected=handoff["receipt_sha256"]
                    if case=="rollback-plan-host-dba-stale":
                        expected="0"*64
                    if case=="rollback-plan-host-dba-identity":
                        db_identity["database_oid"]=101
                    if case=="rollback-plan-host-dba-writers":
                        monkeypatch.setattr(host.backup,"require_no_other_sessions",lambda url:False)
                    if case=="rollback-plan-host-dba-archive":
                        (state_dir/"backups/gdc-postgres-20261216T000003Z.dump").write_bytes(b"changed")
                    resume_args=dict(expected_receipt_sha256=expected,confirm="ROLLBACK",writers_quiesced=True,**resume_opts)
                    if case in ("rollback-plan-host-dba-nonempty","rollback-plan-host-dba-stale",
                                "rollback-plan-host-dba-identity","rollback-plan-host-dba-writers","rollback-plan-host-dba-archive"):
                        with pytest.raises(tx.RecoveryRequired):
                            h.resume_external_rollback(**resume_args)
                        assert current_event()==row and calls==["stop","backup"]
                    else:
                        status=h.resume_external_rollback(**resume_args)
                        if case=="rollback-plan-host-dba-uncertain":
                            assert status==6 and current_event()["phase"]=="RESTORING"
                            assert calls==["stop","backup","reload","restore"]
                        else:
                            assert calls==["stop","backup","reload","restore","activate"]
                            if case=="rollback-plan-host-dba-reconcile":
                                assert status==6 and current_event()["phase"]=="VERIFYING"
                                h.reinstall_health=lambda:True
                                assert h.reconcile_rollback(confirm="ROLLBACK",
                                    expected_plan_sha256=result["rollback_plan_sha256"],**resume_opts)==0
                            else:
                                assert status==0
                            assert current_event()["status"]=="COMMITTED"
                            assert h.reconcile_rollback(confirm="ROLLBACK",
                                expected_plan_sha256=result["rollback_plan_sha256"],**resume_opts)==0
                            assert h.active_upgrade_record()["candidate"]==target_doc
                        before_calls=list(calls)
                        with pytest.raises(tx.RecoveryRequired):
                            h.resume_external_rollback(**resume_args)
                        assert calls==before_calls
                    assert h.receipt.read_bytes()==original_host
                    assert (root/".install-units.json").read_bytes()==original_units
                    return
                status=h.execute_rollback(expected_plan_sha256=result["rollback_plan_sha256"],confirm="ROLLBACK",writers_quiesced=True,**opts)
                row=current_event()
                reconcile_opts={k:v for k,v in opts.items() if k!="receipt_name"}
                failures={"rollback-plan-host-recreate-error":"RESTORING","rollback-plan-host-db-drift":"RESTORING",
                    "rollback-plan-host-archive-drift":"BACKING_UP","rollback-plan-host-safety-drift":"RESTORING"}
                if case in failures:
                    assert status==6 and row["status"]=="RECOVERY_REQUIRED" and row["phase"]==failures[case]
                    assert "activate" not in calls
                    before_calls=list(calls)
                    with pytest.raises(tx.RecoveryRequired):
                        h.reconcile_rollback(confirm="ROLLBACK",expected_plan_sha256=result["rollback_plan_sha256"],**reconcile_opts)
                    assert calls==before_calls
                else:
                    assert calls==["stop","backup","reload","recreate","restore","activate"]
                    if case in ("rollback-plan-host-reconcile","rollback-plan-host-reconcile-drift",
                        "rollback-plan-host-directory-drift","rollback-plan-host-source-drift"):
                        assert status==6 and row["phase"]=="VERIFYING"
                        h.reinstall_health=lambda:True
                        if case in ("rollback-plan-host-reconcile-drift","rollback-plan-host-directory-drift","rollback-plan-host-source-drift"):
                            if case=="rollback-plan-host-reconcile-drift":
                                db_identity["database_oid"]=102
                            elif case=="rollback-plan-host-directory-drift":
                                folder=state_dir/"backups"
                                folder.rename(state_dir/"backup-original")
                                shutil.copytree(state_dir/"backup-original",folder)
                            else:
                                (active_payload/"SHA256SUMS").write_text("changed source inventory")
                            with pytest.raises(tx.RecoveryRequired):
                                h.reconcile_rollback(confirm="ROLLBACK",expected_plan_sha256=result["rollback_plan_sha256"],**reconcile_opts)
                            assert current_event()["status"]=="RECOVERY_REQUIRED"
                            assert calls==["stop","backup","reload","recreate","restore","activate"]
                            return
                        assert h.reconcile_rollback(confirm="ROLLBACK",expected_plan_sha256=result["rollback_plan_sha256"],**reconcile_opts)==0
                    else:
                        assert status==0
                    assert current_event()["status"]=="COMMITTED"
                    new_args={} if choose_original else dict(candidate_payload=active_payload,candidate_doc=target_doc,candidate_workspace=tmp_path)
                    assert h.reinstall_admission(**new_args)["status"]=="ALREADY_INSTALLED"
                    assert h.active_upgrade_record()["candidate"]==target_doc
                    assert h.reconcile_rollback(confirm="ROLLBACK",expected_plan_sha256=result["rollback_plan_sha256"],**reconcile_opts)==0
                    if case=="rollback-plan-host-next":
                        monkeypatch.setattr(db,"bootstrap_module",real_bootstrap)
                        monkeypatch.setattr(db,"pre_upgrade_existing",lambda *a:"head3")
                        monkeypatch.setattr(host.prepare,"prepare_candidate",lambda path,*a,**kw:
                            (candidate_tree(path),{"canonical":{"signature_verified":True}})[1])
                        next_args=dict(active_payload=active_payload,active_doc=target_doc,active_workspace=tmp_path)
                        latest=current_event()
                        prepared=h.prepare_upgrade(payload,last_doc,{},tmp_path,**next_args)
                        assert prepared["previous_sha256"]==upgrade.digest(latest)
                        assert h.verify_upgrade_prepared(payload,last_doc,tmp_path,**next_args)==prepared
                assert h.receipt.read_bytes()==original_host
                assert (root/".install-units.json").read_bytes()==original_units
                return
            if case.startswith("rollback-plan-run-"):
                target=old if choose_original else new
                target_doc=selected["source"]
                target_revision=selected["source_revision"]
                calls=[]
                with host.backup.private_directory(state_dir/"backups") as directory:
                    _,files=upgrade.verified_rollback_archive(directory,selected)
                    safety_name="gdc-postgres-20261216T000003Z.dump"
                    safety_cfg=safety_name.removesuffix(".dump")+".config.tar"
                    data=b"PGDMPsafety-fixture"
                    host.backup.put(directory,safety_name,data)
                    host.backup.put(directory,safety_name+".sha256",
                        f"{hashlib.sha256(data).hexdigest()}  {safety_name}\n".encode())
                    host.backup.config_tar(directory,safety_cfg,{
                        "etc/datarelay-control/datarelay-control.env":conf.read_bytes(),
                        "var/lib/datarelay-control/tls/server.crt":(state_dir/"tls/server.crt").read_bytes(),
                        "var/lib/datarelay-control/tls/server.key":(state_dir/"tls/server.key").read_bytes()})
                    safety={"schema_version":1,"kind":"native_postgres_backup",**active_doc,
                        "mode":"external","revision":None,"dump":host.backup.fingerprint(directory,safety_name),
                        "config":host.backup.fingerprint(directory,safety_cfg)}
                    host.backup.put(directory,safety_name+".native.json",(json.dumps(safety)+"\n").encode())
                    safety_ref={"archive":safety,
                        "receipt_sha256":host.backup.fingerprint(directory,safety_name+".native.json")["sha256"]}
                def quiesce(e):
                    calls.append("stop")
                    assert tx.read_json(root/upgrade.RECEIPT)==e.row
                    return True
                def capture(e):
                    calls.append("backup")
                    return None if case=="rollback-plan-run-missing-safety" else safety_ref
                def configure(e):
                    calls.append("configure")
                    if case=="rollback-plan-run-missing-file":
                        return True
                    body=files["etc/datarelay-control/datarelay-control.env"]
                    if conf.read_bytes()!=body:
                        upgrade.replace_owned_file(conf,parent_identity=host.identity(etc),before=owned(conf),after=body,
                            record=lambda r:e.record_file({"key":"configuration",**r}))
                    return True
                def units(e):
                    calls.append("units")
                    bodies=svc.expected_files(target,dedicated=False)
                    for change in result["units"]:
                        kind,name=change["kind"],change["name"]
                        path={"unit":systemd,"tmpfiles":tmpfiles}[kind]/name
                        upgrade.replace_owned_file(path,parent_identity=host.identity(path.parent),before=owned(path),
                            after=bodies[kind,name],record=lambda r,k="unit:"+kind+":"+name:e.record_file({"key":k,**r}))
                    return True
                def switch(e):
                    calls.append("switch")
                    return tx.switch_current(root,expected="releases/"+active.name,target="releases/"+target.name)
                def restore(e):
                    calls.append("restore")
                    assert e.row["execution"]["restore_possible"] is True
                    if case=="rollback-plan-run-uncertain":
                        raise RuntimeError("fixture restore uncertainty")
                    return {"archive":result["archive"]["dump"],"revision":target_revision}
                def activate(e):
                    calls.append("activate")
                    assert e.row["execution"]["restored"]["revision"]==target_revision
                    return case!="rollback-plan-run-reconcile"
                def verify(e):
                    calls.append("verify")
                    assert tx.current_target(root)=="releases/"+target.name
                    assert conf.read_bytes()==files["etc/datarelay-control/datarelay-control.env"]
                    return {"source":e.row["source"],"candidate":target_doc,"head":target_revision,
                        "tree_sha256":seal(target),"configuration_sha256":host.packages.digest(conf),
                        "plan_sha256":e.row["plan_sha256"],"backup_receipt":safety_ref,"verified":True}
                callbacks=dict(quiesce=quiesce,capture=capture,configure=configure,update_units=units,
                    switch=switch,restore=restore,activate=activate,verify=verify)
                with tx.exclusive(root):
                    if case=="rollback-plan-run-unconfirmed":
                        with pytest.raises(ValueError):
                            upgrade.run_rollback(root,original,result,expected_plan=result,confirm="",writers_quiesced=True,**callbacks)
                        assert not calls and (root/upgrade.RECEIPT).read_bytes()==saved
                        return
                    status=upgrade.run_rollback(root,original,result,expected_plan=result,confirm="ROLLBACK",
                        writers_quiesced=True,**callbacks)
                    chain=upgrade.read_chain(root,original)
                    event=chain[-1]
                    assert event["operation"]=="rollback"
                    assert tx.read_json(upgrade.history_path(root,upgrade.digest(chain[-2])))==chain[-2]
                    if case in ("rollback-plan-run-uncertain","rollback-plan-run-missing-safety","rollback-plan-run-missing-file"):
                        assert status==6 and event["status"]=="RECOVERY_REQUIRED"
                        assert event["phase"]=={"rollback-plan-run-uncertain":"RESTORING",
                            "rollback-plan-run-missing-safety":"BACKING_UP","rollback-plan-run-missing-file":"CONFIGURING"}[case]
                        before_calls=list(calls)
                        with pytest.raises(tx.RecoveryRequired):
                            upgrade.reconcile_rollback(root,original,confirm="ROLLBACK",
                                expected_plan_sha256=result["rollback_plan_sha256"],verify=verify)
                        with pytest.raises(tx.RecoveryRequired):
                            upgrade.run_rollback(root,original,result,expected_plan=result,confirm="ROLLBACK",
                                writers_quiesced=True,**callbacks)
                        assert calls==before_calls
                        with pytest.raises(tx.RecoveryRequired):
                            upgrade.begin_successor(root,original,last_doc,expected_previous=event)
                    else:
                        if case=="rollback-plan-run-reconcile":
                            assert status==6 and event["phase"]=="ACTIVATING"
                            before_calls=list(calls)
                            assert upgrade.reconcile_rollback(root,original,confirm="ROLLBACK",
                                expected_plan_sha256=result["rollback_plan_sha256"],verify=verify)==0
                            assert calls==before_calls+["verify"]
                        else:
                            assert status==0
                        chain=upgrade.read_chain(root,original)
                        assert chain[-1]["status"]=="COMMITTED"
                        assert chain[-1]["execution"]["migration_possible"] is False
                        assert upgrade.committed_versions(original,chain)[0]==target_doc
                        assert upgrade.rollback_ancestors(chain)==([] if choose_original else [(0,chain[0])])
                        release,projection=h.history_resource_projection(h.read(),chain)
                        assert release==target and projection["config_identity"]==host.identity(conf)
                        assert projection["config_sha256"]==host.packages.digest(conf)
                if case in ("rollback-plan-run-uncertain","rollback-plan-run-missing-safety","rollback-plan-run-missing-file"):
                    assert h.reinstall_admission(**args)["status"]=="RECOVERY_REQUIRED"
                else:
                    active=target
                    revision=target_revision
                    new_args={} if choose_original else dict(candidate_payload=active_payload,candidate_doc=target_doc,candidate_workspace=tmp_path)
                    assert h.reinstall_admission(**new_args)["status"]=="ALREADY_INSTALLED"
                    assert h.active_upgrade_record()["candidate"]==target_doc
                    with tx.exclusive(root):
                        latest=upgrade.read_chain(root,original)[-1]
                        next_source,next_row=upgrade.begin_successor(root,original,last_doc,expected_previous=latest)
                        assert next_source["version"]==target.name and next_row["previous_sha256"]==upgrade.digest(latest)
                assert h.receipt.read_bytes()==original_host
                assert (root/".install-units.json").read_bytes()==original_units
                return
        assert (root/upgrade.RECEIPT).read_bytes()==saved
        assert h.receipt.read_bytes()==original_host
        assert (root/".install-units.json").read_bytes()==original_units
        assert tx.current_target(root)=="releases/"+active.name
        return
    if case.startswith("restore-"):
        # Controlled DB/service adapters only; actual receipt/archive files
        # remain in pytest's isolated temporary directory.
        h.database_url=("postgresql://datarelay_control:fixture@127.0.0.1:55433/datarelay_control"
                        if dedicated else "postgresql://fixture:fixture@localhost/fixture")
        values={"DATABASE_URL":h.database_url,"ENCRYPTION_KEY":"fixture-key",
                "GDC_PROTECTION_HASH_SALT":"fixture-salt"}
        monkeypatch.setattr(db,"read_config",lambda *a:values)
        monkeypatch.setattr(db,"bootstrap_module",lambda *a:SimpleNamespace(
            parse_native_env=lambda text:values))
        source_args={"active_payload":active_payload,"active_doc":active_doc,"active_workspace":tmp_path}
        if case=="restore-after-repair":
            (systemd/svc.API).unlink()
            assert h.repair_unit_files(**source_args)["files_restored"]==1
            saved=(root/upgrade.RECEIPT).read_bytes()
        name="gdc-postgres-20261216T010000Z.dump"
        safety_name="gdc-postgres-20261216T010001Z.dump"
        folder=state_dir/"backups"
        canonical={
            "etc/datarelay-control/datarelay-control.env":str(conf).lstrip("/"),
            "var/lib/datarelay-control/tls/server.crt":str(state_dir/"tls/server.crt").lstrip("/"),
            "var/lib/datarelay-control/tls/server.key":str(state_dir/"tls/server.key").lstrip("/")}
        monkeypatch.setattr(host.backup,"archive_list",lambda stream:b"1; 1259 100 TABLE public fixture fixture\n")
        def fixture_archive(filename,doc,rev,files=None):
            with host.backup.private_directory(folder) as directory:
                data=b"PGDMPfixture"
                host.backup.put(directory,filename,data)
                host.backup.put(directory,filename+".sha256",f"{hashlib.sha256(data).hexdigest()}  {filename}\n".encode())
                config=None
                if files is not None:
                    config_name=filename.removesuffix(".dump")+".config.tar"
                    host.backup.config_tar(directory,config_name,files)
                    config=host.backup.fingerprint(directory,config_name)
                archive={"schema_version":1,"kind":"native_postgres_backup",**doc,
                    "mode":plan["mode"],"revision":rev,"dump":host.backup.fingerprint(directory,filename),"config":config}
                host.backup.put(directory,filename+".native.json",(json.dumps(archive)+"\n").encode())
                return archive
        source_doc=active_doc
        source_revision=revision
        source_config=None
        if case=="restore-older":
            source_doc=CANDIDATE
            source_revision="head1"
            source_config={"etc/datarelay-control/datarelay-control.env":ORIGINAL,
                "var/lib/datarelay-control/tls/server.crt":b"fixture cert",
                "var/lib/datarelay-control/tls/server.key":b"fixture key"}
        if case=="restore-foreign":
            source_doc={**active_doc,"artifact_sha256":"8"*64}
        archive=fixture_archive(name,source_doc,source_revision,source_config)
        running=True
        calls=[]
        def unit_state(unit):
            return {"UnitFileState":"enabled",
                    "ActiveState":"active" if running and unit!=svc.MIGRATE else "inactive"}
        def stop():
            nonlocal running
            calls.append("stop")
            running=False
            return True
        def resume():
            nonlocal running
            calls.append("activate")
            running=True
            return True
        h.units=SimpleNamespace(state=unit_state,
            maintenance_snapshot=lambda **kw:{unit:unit_state(unit)["ActiveState"] for unit in svc.UNITS},
            maintenance_stopped=lambda:not running,quiesce_for_restore=stop,
            resume_after_restore=resume,start_migrate_unit=lambda:True)
        def latest_restore():
            return tx.read_json(root/upgrade.RECEIPT)["execution"]["maintenance"]["restore"]
        def compatible(release,config,rev):
            assert release==active and rev==source_revision
            return "wrong_head" if case=="restore-head-drift" else revision
        monkeypatch.setattr(db,"compatible_revision",compatible)
        def empty(env):
            if case=="restore-nonempty":
                raise tx.RecoveryRequired("fixture target not empty")
        monkeypatch.setattr(host.backup,"require_empty_target",empty)
        monkeypatch.setattr(host.backup,"require_no_other_sessions",lambda url:True)
        database_identity={"system_identifier":"123456","database_oid":100,"sessions":0}
        if dedicated:
            monkeypatch.setattr(db,"dedicated_restore_identity",lambda **kw:dict(database_identity))
            def recreate(**kw):
                assert not running and latest_restore()["phase"]=="RECREATING"
                assert kw["expected"]==database_identity and kw["confirm"]=="RESTORE"
                calls.append("recreate")
                if case=="restore-dedicated-recreate-error":
                    raise RuntimeError("fixture recreation uncertainty")
                database_identity["database_oid"]=101
                return dict(database_identity)
            monkeypatch.setattr(db,"recreate_dedicated_database",recreate)
        else:
            monkeypatch.setattr(db,"recreate_dedicated_database",lambda **kw:pytest.fail("external recreation forbidden"))
        def capture(release,folder,**kw):
            assert not running and release==active
            assert latest_restore()["phase"]=="BACKING_UP"
            assert kw["revision"]==(revision if dedicated else None) and kw["version"]==active.name
            assert kw["revalidate"]()
            calls.append("backup")
            return fixture_archive(safety_name,active_doc,revision if dedicated else None,
                {name:kw["config_files"][path] for name,path in canonical.items()})
        monkeypatch.setattr(host.backup,"create_backup",capture)
        def restore(directory,name,**kw):
            assert not running and latest_restore()["phase"]=="RESTORING"
            assert latest_restore()["pre_restore"]["dump"]["name"]==safety_name
            assert host.backup.verify_backup(directory,name,mode=plan["mode"])==archive
            calls.append("restore")
            if case=="restore-dedicated-identity-drift":
                database_identity["database_oid"]=102
        monkeypatch.setattr(host.backup,"restore_empty_archive",restore)
        def migrate(release,config,rev,**kw):
            assert not running and release==active and rev==source_revision
            calls.append("migrate")
            if case=="restore-migration-error":
                raise RuntimeError("fixture migration error")
            return {"repo_heads":[revision]}
        monkeypatch.setattr(db,"migrate_restored",migrate)
        if case in ("restore-foreign","restore-unconfirmed","restore-nonempty","restore-head-drift"):
            with pytest.raises((ValueError,tx.RecoveryRequired)):
                h.restore_installed(name,confirm="" if case=="restore-unconfirmed" else "RESTORE",
                    writers_quiesced=True,**source_args)
            assert not calls and (root/upgrade.RECEIPT).read_bytes()==saved
        else:
            reconcile_cases=("restore-reconcile","restore-tampered","restore-dedicated-reconcile","restore-dedicated-reconcile-drift")
            if case in reconcile_cases:
                # Dedicated source health must pass before restoration.
                h.reinstall_health=lambda:"activate" not in calls
            result=h.restore_installed(name,confirm="RESTORE",writers_quiesced=True,**source_args)
            if case in ("restore-dedicated-recreate-error","restore-dedicated-identity-drift"):
                assert result["status"]=="RECOVERY_REQUIRED"
                expected_phase="RECREATING" if case=="restore-dedicated-recreate-error" else "RESTORED"
                assert result["phase"]==expected_phase
                before_calls=list(calls)
                with pytest.raises(tx.RecoveryRequired):
                    h.restore_installed(name,confirm="RESTORE",writers_quiesced=True,**source_args)
                with pytest.raises(tx.RecoveryRequired,match="operator recovery"):
                    h.reconcile_restore(confirm="RESTORE",**source_args)
                assert calls==before_calls and "migrate" not in calls
            elif case=="restore-migration-error":
                assert result["status"]=="RECOVERY_REQUIRED" and result["phase"]=="MIGRATING"
                with pytest.raises(tx.RecoveryRequired,match="operator recovery"):
                    h.reconcile_restore(confirm="RESTORE",**source_args)
                assert calls==["stop","backup","restore","migrate"]
            else:
                expected_calls=["stop","backup"]+(["recreate"] if dedicated else [])+["restore","migrate","activate"]
                assert calls==expected_calls
                if case in reconcile_cases:
                    assert result["status"]=="RECOVERY_REQUIRED" and result["phase"]=="VERIFYING"
                    assert h.reinstall_admission(**args)["status"]=="RECOVERY_REQUIRED"
                    with pytest.raises(tx.RecoveryRequired):
                        h.restore_installed(name,confirm="RESTORE",writers_quiesced=True,**source_args)
                    h.reinstall_health=lambda:True
                    if case in ("restore-tampered","restore-dedicated-reconcile-drift"):
                        if case=="restore-tampered":
                            (folder/safety_name).write_bytes(b"changed fixture")
                        else:
                            database_identity["database_oid"]=102
                        with pytest.raises(tx.RecoveryRequired):
                            h.reconcile_restore(confirm="RESTORE",**source_args)
                    else:
                        assert h.reconcile_restore(confirm="RESTORE",**source_args)["status"]=="RESTORED"
                else:
                    assert result["status"]=="RESTORED"
                if case not in ("restore-tampered","restore-dedicated-reconcile-drift"):
                    assert latest_restore()["status"]=="VERIFIED"
                    assert latest_restore()["version"]==active.name
                    assert h.reinstall_admission(**args)["status"]=="ALREADY_INSTALLED"
                    assert h.reconcile_restore(confirm="RESTORE",**source_args)["status"]=="ALREADY_RESTORED"
                assert calls==expected_calls
        assert h.receipt.read_bytes()==original_host
        assert (root/".install-units.json").read_bytes()==original_units
        assert tx.current_target(root)=="releases/"+active.name
        return
    if case.startswith("repair-"):
        h.database_url="postgresql://fixture@localhost/fixture"
        source_args={} if case=="repair-first-reversed" else {"active_payload":active_payload,"active_doc":active_doc,"active_workspace":tmp_path}
        if case=="repair-wrong-bundle":
            with pytest.raises(tx.RecoveryRequired):
                h.repair_current(**{**source_args,"active_doc":SOURCE})
            assert (root/upgrade.RECEIPT).read_bytes()==saved
        elif case.startswith("repair-unit"):
            unit=systemd/svc.API
            expected=unit.read_bytes()
            unit.unlink()
            if case=="repair-unit-foreign":
                unit.write_bytes(b"foreign fixture")
                with pytest.raises(tx.RecoveryRequired):
                    h.repair_unit_files(**source_args)
                assert unit.read_bytes()==b"foreign fixture"
                assert (root/upgrade.RECEIPT).read_bytes()==saved
            else:
                if case=="repair-unit-reconcile":
                    publish=svc.publish
                    def interrupted(*a,**kw):
                        persist=kw["persist"]
                        calls=0
                        def fault():
                            nonlocal calls
                            calls+=1
                            if calls==2:
                                raise RuntimeError("fixture receipt interruption")
                            persist()
                        return publish(*a,**{**kw,"persist":fault})
                    with monkeypatch.context() as patch:
                        patch.setattr(svc,"publish",interrupted)
                        assert h.repair_unit_files(**source_args)["status"]=="RECOVERY_REQUIRED"
                    assert unit.read_bytes()==expected
                    inode=unit.stat().st_ino
                    assert h.reinstall_admission(**args)["status"]=="RECOVERY_REQUIRED"
                    assert h.repair_unit_files(**source_args)["files_restored"]==0
                    assert unit.stat().st_ino==inode
                else:
                    assert h.repair_unit_files(**source_args)["files_restored"]==1
                assert unit.read_bytes()==expected
                assert h.reinstall_admission(**args)["status"]=="ALREADY_INSTALLED"
                assert h.repair_unit_files(**source_args)["status"]=="ALREADY_INSTALLED"
                if case=="repair-unit-repeat":
                    unit.unlink()
                    assert h.repair_unit_files(**source_args)["files_restored"]==1
                    assert h.reinstall_admission(**args)["status"]=="ALREADY_INSTALLED"
                latest=upgrade.read_chain(root,original)[-1]
                repair=latest["execution"]["maintenance"]["unit_repair"]
                assert repair["status"]=="VERIFIED"
                assert repair["files"][0]["after"]["inode"]==unit.stat().st_ino
        elif case.startswith("repair-runtime"):
            inactive=[svc.API]
            started=[]
            h.units.runtime_repair_candidates=lambda:list(inactive)
            h.units.state=lambda name:{"UnitFileState":"enabled",
                "ActiveState":"inactive" if name in inactive or name==svc.MIGRATE else "active"}
            def start(unit):
                assert unit in inactive
                started.append(unit)
                inactive.remove(unit)
                return True
            h.units.start_repair_unit=start
            if case=="repair-runtime-foreign":
                (systemd/svc.API).write_bytes(b"foreign fixture")
                with pytest.raises(tx.RecoveryRequired):
                    h.repair_runtime(**source_args)
                assert not started and (root/upgrade.RECEIPT).read_bytes()==saved
            else:
                if case=="repair-runtime-reconcile":
                    h.reinstall_health=lambda:False
                    assert h.repair_runtime(**source_args)["status"]=="RECOVERY_REQUIRED"
                    assert h.reinstall_admission(**args)["status"]=="RECOVERY_REQUIRED"
                    with pytest.raises(tx.RecoveryRequired):
                        h.repair_current(**source_args)
                    h.reinstall_health=lambda:True
                assert h.repair_runtime(**source_args)["status"]=="REPAIRED"
                assert started==[svc.API]
                assert h.repair_runtime(**source_args)["status"]=="ALREADY_INSTALLED"
                assert h.reinstall_admission(**args)["status"]=="ALREADY_INSTALLED"
        else:
            if case=="repair-pointer-foreign":
                (root/"current").unlink()
                (root/"current").symlink_to("releases/"+old.name)
                with pytest.raises(tx.RecoveryRequired):
                    h.repair_current(**source_args)
                assert tx.current_target(root)=="releases/"+old.name
                assert (root/upgrade.RECEIPT).read_bytes()==saved
            else:
                (root/"current").unlink()
                if case=="repair-pointer-reconcile":
                    h.reinstall_health=lambda:False
                    assert h.repair_current(**source_args)["status"]=="RECOVERY_REQUIRED"
                    assert h.reinstall_admission(**args)["status"]=="RECOVERY_REQUIRED"
                    with pytest.raises(tx.RecoveryRequired):
                        h.repair_runtime(**source_args)
                    with tx.exclusive(root):
                        latest=upgrade.read_chain(root,original)[-1]
                        with pytest.raises(tx.RecoveryRequired):
                            upgrade.begin_successor(root,original,last_doc,expected_previous=latest)
                    h.reinstall_health=lambda:True
                    assert h.repair_current(**source_args)=={"status":"REPAIRED","changed":False,"reconciled":True}
                else:
                    assert h.repair_current(**source_args)=={"status":"REPAIRED","changed":True}
                assert h.repair_current(**source_args)["status"]=="ALREADY_INSTALLED"
                assert h.reinstall_admission(**args)["status"]=="ALREADY_INSTALLED"
                assert tx.current_target(root)=="releases/"+active.name
                if case=="repair-then-successor":
                    monkeypatch.setattr(db,"pre_upgrade_existing",lambda *a:"head3")
                    monkeypatch.setattr(host.prepare,"prepare_candidate",lambda path,*a,**kw:
                        (candidate_tree(path),{"canonical":{"signature_verified":True}})[1])
                    latest=upgrade.read_chain(root,original)[-1]
                    prepared=h.prepare_upgrade(payload,last_doc,{},tmp_path,**source_args)
                    assert prepared["previous_sha256"]==upgrade.digest(latest)
                    assert tx.read_json(upgrade.history_path(root,upgrade.digest(latest)))==latest
                    assert h.verify_upgrade_prepared(payload,last_doc,tmp_path,**source_args)==prepared
        assert h.receipt.read_bytes()==original_host
        assert (root/".install-units.json").read_bytes()==original_units
        return
    if case.startswith(("stage-","execute-")):
        source_args={"active_payload":active_payload,"active_doc":active_doc,"active_workspace":tmp_path}
        if case=="execute-after-unit-repair":
            h.database_url="postgresql://fixture@localhost/fixture"
            (systemd/svc.API).unlink()
            assert h.repair_unit_files(**source_args)["files_restored"]==1
            saved=(root/upgrade.RECEIPT).read_bytes()
        monkeypatch.setattr(db,"pre_upgrade_existing",lambda candidate,config,rev:"head3")
        def stage(path,*args,**kw):
            if case=="stage-failure":
                raise RuntimeError("fixture stage failure")
            candidate_tree(path)
            (path/ENV_TEMPLATE).write_text((path/ENV_TEMPLATE).read_text()+"THIRD_SETTING=true\n")
            if case=="stage-source-drift":
                conf.write_bytes(b"changed during staging")
            return {"canonical":{"signature_verified":True}}
        monkeypatch.setattr(host.prepare,"prepare_candidate",stage)
        if case=="stage-repeat":
            assert h.prepare_upgrade(payload,CANDIDATE,{},tmp_path,**source_args)["status"]=="VERSION_REFUSED"
            assert (root/upgrade.RECEIPT).read_bytes()==saved
        elif case in ("stage-failure","stage-source-drift"):
            with pytest.raises(RuntimeError):
                h.prepare_upgrade(payload,last_doc,{},tmp_path,**source_args)
            assert tx.read_json(root/upgrade.RECEIPT)["status"]=="RECOVERY_REQUIRED"
        else:
            package_case=case.startswith("execute-packages-")
            package_actions=[{"package":"nginx","previous":"1.0","candidate":"1.1"}]
            package_before={"status_sha256":"1"*64,"extended_states_sha256":"2"*64}
            package_after={**package_before,"status_sha256":"3"*64}
            package_state=package_before
            if package_case:
                def plan_packages(repository,*a,**kw):
                    if repository==payload/"debs":
                        return {"install_actions":package_actions if package_state==package_before else []}
                    if package_state==package_after and case=="execute-packages-source-incompatible":
                        return {"install_actions":package_actions}
                    return {"install_actions":[]}
                monkeypatch.setattr(host.packages.planner,"plan",plan_packages)
                monkeypatch.setattr(host.packages,"package_state",lambda:package_state)
            prepared=h.prepare_upgrade(payload,last_doc,{},tmp_path,**source_args)
            assert prepared["source"]==active_doc
            assert prepared["source_revision"]==revision
            assert prepared["status"]=="PREPARED"
            assert h.verify_upgrade_prepared(payload,last_doc,tmp_path,**source_args)==prepared
            if case=="stage-success":
                with pytest.raises(tx.RecoveryRequired,match="authenticated active candidate"):
                    h.execute_prepared_upgrade(payload,last_doc,tmp_path,confirm="UPGRADE",writers_quiesced=True)
            else:
                # Exercise only isolated temporary release/config/unit files.
                # No real systemd, database, credentials or external endpoint.
                from install_backup import private_directory, put, config_tar, fingerprint
                source_release=active
                source_revision=revision
                source_body=conf.read_bytes()
                target=root/"releases"/last_doc["version"]
                h.database_url="postgresql://fixture@localhost/fixture"
                running=True
                calls=[]
                def unit_state(name):
                    return {"UnitFileState":"enabled","ActiveState":"active" if running and name!=svc.MIGRATE else "inactive"}
                def snapshot(**kw):
                    return {name:unit_state(name)["ActiveState"] for name in svc.UNITS}
                def stop():
                    nonlocal running
                    calls.append("stop")
                    running=False
                    return True
                def reload():
                    calls.append("reload")
                    return case!="execute-reversal" or calls.count("reload")>1
                def resume():
                    nonlocal running
                    calls.append("start")
                    if case=="execute-activation-error":
                        return False
                    running=True
                    return not case.startswith("execute-reconcile-")
                h.units=SimpleNamespace(state=unit_state,maintenance_snapshot=snapshot,
                    maintenance_stopped=lambda:not running,quiesce_for_restore=stop,
                    reload_upgrade_units=reload,resume_after_restore=resume,start_migrate_unit=lambda:True)
                def migration(release,config,*,fresh):
                    assert release in (source_release,target)
                    return {"repo_heads":[revision],"db_revision_is_head":True}
                monkeypatch.setattr(db,"migration_check",migration)
                def migrate(release,config,rev,**kw):
                    nonlocal revision
                    calls.append("migrate")
                    assert release==target and rev==source_revision and not running
                    if case=="execute-migration-error":
                        return {"repo_heads":["wrong"]}
                    revision="head3"
                    return {"repo_heads":[revision]}
                monkeypatch.setattr(db,"migrate_restored",migrate)
                monkeypatch.setattr(host.backup,"require_no_other_sessions",lambda url:True)
                monkeypatch.setattr(host.backup,"archive_list",lambda stream:b"1; 1259 100 TABLE public fixture fixture\n")
                dump_name="gdc-postgres-20261216T000000Z.dump"
                config_name=dump_name.removesuffix(".dump")+".config.tar"
                canonical={
                    "etc/datarelay-control/datarelay-control.env":str(conf).lstrip("/"),
                    "var/lib/datarelay-control/tls/server.crt":str(state_dir/"tls/server.crt").lstrip("/"),
                    "var/lib/datarelay-control/tls/server.key":str(state_dir/"tls/server.key").lstrip("/")}
                def capture(release,folder,**kw):
                    calls.append("backup")
                    assert release==source_release and kw["revision"]==source_revision
                    assert kw["version"]==source_release.name and not running
                    assert kw["revalidate"]()
                    files={name:kw["config_files"][path] for name,path in canonical.items()}
                    if case=="execute-backup-error":
                        files["etc/datarelay-control/datarelay-control.env"]=b"wrong fixture config"
                    with private_directory(folder) as directory:
                        data=b"PGDMPfixture"
                        put(directory,dump_name,data)
                        put(directory,dump_name+".sha256",f"{hashlib.sha256(data).hexdigest()}  {dump_name}\n".encode())
                        config_tar(directory,config_name,files)
                        archive={"schema_version":1,"kind":"native_postgres_backup","version":kw["version"],
                            "artifact_sha256":kw["artifact_sha256"],"mode":kw["mode"],"revision":kw["revision"],
                            "dump":fingerprint(directory,dump_name),"config":fingerprint(directory,config_name)}
                        put(directory,dump_name+".native.json",(json.dumps(archive)+"\n").encode())
                    if case=="execute-candidate-drift":
                        (payload/"SHA256SUMS").write_text("changed candidate fixture inventory")
                    return archive
                monkeypatch.setattr(host.backup,"create_backup",capture)
                verified=h.upgrade_verified_backup
                def translated(execution):
                    row,files=verified(execution)
                    return row,{path:files[name] for name,path in canonical.items()}
                h.upgrade_verified_backup=translated
                if case=="execute-source-drift":
                    conf.write_bytes(b"changed fixture config")
                if case=="execute-active-payload-drift":
                    (active_payload/"SHA256SUMS").write_text("changed inventory")
                if case=="execute-package-drift":
                    monkeypatch.setattr(host.packages.planner,"plan",lambda *a,**kw:{"install_actions":[{"package":"fixture"}]})
                if case in ("execute-source-drift","execute-active-payload-drift","execute-package-drift","execute-unconfirmed"):
                    with pytest.raises((tx.RecoveryRequired,ValueError)):
                        h.execute_prepared_upgrade(payload,last_doc,tmp_path,
                            confirm="" if case=="execute-unconfirmed" else "UPGRADE",
                            writers_quiesced=True,**source_args)
                    assert not calls and tx.read_json(root/upgrade.RECEIPT)==prepared
                    assert h.receipt.read_bytes()==original_host
                    assert (root/".install-units.json").read_bytes()==original_units
                    assert tx.current_target(root)=="releases/"+active.name
                    return
                if package_case:
                    identity={"database":"fixture","role":"fixture","database_oid":42,"system_identifier":"12345",
                        "server_address":"127.0.0.1","port":5432,"version":160002,"primary":True}
                    monkeypatch.setattr(host.backup,"external_rollback_identity",lambda url:identity)
                    def apply_packages(candidate_payload,workspace,directory,actions,*,mode):
                        nonlocal package_state
                        assert not running and calls==["stop","backup"]
                        assert actions==package_actions and mode=="external"
                        calls.append("apt")
                        package_state=package_after
                        tx.atomic_json(directory/".install-packages.json",{"schema_version":2,"status":"APPLYING" if case.endswith("-unknown") else "APPLIED",
                            "actions":actions,"effect_started":True,"before_package_state":package_before,
                            "after_package_state":package_after,"lock_verified":True,"guards_restored":True,"host_marks_verified":True})
                        return case not in ("execute-packages-error","execute-packages-recover-health","execute-packages-recover-unknown")
                    monkeypatch.setattr(host.packages,"apply_packages",apply_packages)
                    options={**source_args,"allow_package_changes":case!="execute-packages-unconfirmed","external_recovery_identity":True}
                    if case=="execute-packages-unconfirmed":
                        with pytest.raises(tx.RecoveryRequired):
                            h.execute_prepared_upgrade(payload,last_doc,tmp_path,confirm="UPGRADE",writers_quiesced=True,**options)
                        assert not calls and tx.read_json(root/upgrade.RECEIPT)==prepared
                        return
                    if case=="execute-packages-recover-config":
                        configure=h.upgrade_configure
                        def interrupted_config(e):
                            assert configure(e)
                            return False
                        h.upgrade_configure=interrupted_config
                    result=h.execute_prepared_upgrade(payload,last_doc,tmp_path,confirm="UPGRADE",writers_quiesced=True,**options)
                    latest=upgrade.read_chain(root,original)[-1]
                    if case=="execute-packages-success":
                        assert result==0 and running and latest["status"]=="COMMITTED"
                        assert calls==["stop","backup","apt","reload","migrate","start"]
                        assert upgrade.verify_transition_packages(root,latest,live=True)
                        assert h.reinstall_admission(candidate_payload=payload,candidate_doc=last_doc,candidate_workspace=tmp_path)["status"]=="ALREADY_INSTALLED"
                    else:
                        assert result==6 and not running and latest["status"]=="RECOVERY_REQUIRED"
                        assert latest["execution"]["package_transition"]["status"]==("APPLIED" if case.endswith("-config") else "APPLYING")
                        assert calls==["stop","backup","apt"]
                        assert tx.current_target(root)=="releases/"+source_release.name
                        assert h.reinstall_admission(**args)["status"]=="RECOVERY_REQUIRED"
                        from contextlib import nullcontext
                        monkeypatch.setattr(host.packages,"package_cleanup_lock",nullcontext)
                        monkeypatch.setattr(db,"read_config",lambda release,config:db.bootstrap_module(release).parse_native_env(config.read_text()))
                        h.database_url=db.read_config(source_release,conf)["DATABASE_URL"]
                        recovery_args={**source_args,"confirm":"RECOVER","writers_quiesced":True,
                            "expected_receipt_sha256":upgrade.digest(latest)}
                        if case in ("execute-packages-source-incompatible","execute-packages-recover-unknown"):
                            with pytest.raises(tx.RecoveryRequired):
                                h.recover_upgrade_packages(payload,last_doc,tmp_path,**recovery_args)
                            assert upgrade.read_chain(root,original)[-1]==latest and not running
                        else:
                            if case.endswith("-health"):
                                h.reinstall_health=lambda:False
                                with pytest.raises(tx.RecoveryRequired):
                                    h.recover_upgrade_packages(payload,last_doc,tmp_path,**recovery_args)
                                pending=upgrade.read_chain(root,original)[-1]
                                assert pending["execution"]["package_recovery"]["status"]=="ACTIVATING" and running
                                h.reinstall_health=lambda:True
                                result=h.recover_upgrade_packages(payload,last_doc,tmp_path,
                                    **{**recovery_args,"expected_receipt_sha256":upgrade.digest(pending),"reconcile":True})
                            else:
                                result=h.recover_upgrade_packages(payload,last_doc,tmp_path,**recovery_args)
                            assert result["status"]=="RECOVERED" and result["packages_retained"] and running
                            final=upgrade.read_chain(root,original)[-1]
                            assert final["status"]=="ROLLED_BACK" and upgrade.verified_upgrade_reversal(final)
                            assert conf.read_bytes()==source_body
                            assert calls==["stop","backup","apt","start"]
                            assert h.reinstall_admission(**args)["status"]=="ALREADY_INSTALLED"
                            with pytest.raises(tx.RecoveryRequired):
                                h.recover_upgrade_packages(payload,last_doc,tmp_path,
                                    **{**recovery_args,"expected_receipt_sha256":upgrade.digest(final)})
                            assert calls.count("apt")==1
                    assert h.receipt.read_bytes()==original_host
                    assert (root/".install-units.json").read_bytes()==original_units
                    return
                result=h.execute_prepared_upgrade(payload,last_doc,tmp_path,
                    confirm="UPGRADE",writers_quiesced=True,**source_args)
                latest=tx.read_json(root/upgrade.RECEIPT)
                if case in ("execute-success","execute-after-reversal","execute-after-unit-repair"):
                    assert result==0 and latest["status"]=="COMMITTED" and running
                    assert calls==["stop","backup","reload","migrate","start"]
                    assert b"THIRD_SETTING=true" in conf.read_bytes()
                    active=target
                    assert h.reinstall_admission(candidate_payload=payload,candidate_doc=last_doc,candidate_workspace=tmp_path)["status"]=="ALREADY_INSTALLED"
                    assert h.active_upgrade_record()["candidate"]==last_doc
                elif case in ("execute-reversal","execute-backup-error","execute-candidate-drift"):
                    assert result==5 and latest["status"]=="ROLLED_BACK" and running
                    assert conf.read_bytes()==source_body and "migrate" not in calls
                    assert h.reinstall_admission(**args)["status"]=="ALREADY_INSTALLED"
                else:
                    assert result==6 and latest["status"]=="RECOVERY_REQUIRED"
                    assert h.reinstall_admission(**args)["status"]=="RECOVERY_REQUIRED"
                    assert latest["execution"]["migration_possible"] is True
                    assert not latest["execution"].get("rollback_verified")
                    active=target
                    if case.startswith("execute-reconcile-"):
                        assert running and latest["phase"]=="ACTIVATING"
                        expected=upgrade.digest(latest)
                        if case=="execute-reconcile-stale":
                            expected="0"*64
                        elif case=="execute-reconcile-archive":
                            (state_dir/"backups"/dump_name).write_bytes(b"changed")
                        elif case=="execute-reconcile-candidate":
                            (payload/"SHA256SUMS").write_text("changed candidate")
                        elif case=="execute-reconcile-source":
                            (active_payload/"SHA256SUMS").write_text("changed source")
                        elif case=="execute-reconcile-unit":
                            (systemd/svc.API).write_bytes(b"foreign unit")
                        elif case=="execute-reconcile-head":
                            revision="wrong"
                        elif case=="execute-reconcile-runtime":
                            running=False
                        elif case=="execute-reconcile-endpoint":
                            h.database_url="postgresql://fixture@localhost/foreign"
                        kwargs=dict(confirm="" if case=="execute-reconcile-unconfirmed" else "UPGRADE",
                            expected_receipt_sha256=expected,**source_args)
                        before_calls=list(calls)
                        if case=="execute-reconcile-success":
                            assert h.reconcile_upgrade(payload,last_doc,tmp_path,**kwargs)==0
                            latest=tx.read_json(root/upgrade.RECEIPT)
                            assert latest["status"]=="COMMITTED"
                            assert latest["execution"]["reconciliation"]=={"receipt_sha256":expected,
                                "phase":"ACTIVATING","status":"RECOVERY_REQUIRED"}
                            assert h.reconcile_upgrade(payload,last_doc,tmp_path,**kwargs)==0
                            assert h.reinstall_admission(candidate_payload=payload,candidate_doc=last_doc,
                                candidate_workspace=tmp_path)["status"]=="ALREADY_INSTALLED"
                        else:
                            with pytest.raises((tx.RecoveryRequired,ValueError)):
                                h.reconcile_upgrade(payload,last_doc,tmp_path,**kwargs)
                            assert tx.read_json(root/upgrade.RECEIPT)==latest
                        assert calls==before_calls
                    else:
                        assert not running
                        assert latest["phase"]==("MIGRATING" if case=="execute-migration-error" else "ACTIVATING")
                        before_calls=list(calls)
                        with pytest.raises(tx.RecoveryRequired):
                            h.reconcile_upgrade(payload,last_doc,tmp_path,confirm="UPGRADE",
                                expected_receipt_sha256=upgrade.digest(latest),**source_args)
                        assert calls==before_calls
                assert upgrade.read_chain(root,original)[-1]==latest
        assert tx.current_target(root)=="releases/"+active.name
    elif case in ("success","rollback","staged"):
        assert h.reinstall_admission(**args)=={"status":"ALREADY_INSTALLED","changed":False}
        def capture(release,folder,**kw):
            assert release==active
            assert kw["version"]==active_doc["version"] and kw["revision"]==revision
            assert kw["config_files"][str(conf).lstrip("/")]==conf.read_bytes()
            assert kw["revalidate"]()
            return {"version":kw["version"]}
        monkeypatch.setattr(host.backup,"create_backup",capture)
        assert h.backup_installed(with_config=True,**args)=={"version":active_doc["version"]}
        assert h.active_upgrade_record()["candidate"]==active_doc
        assert (root/upgrade.RECEIPT).read_bytes()==saved
    else:
        assert h.reinstall_admission(**args)["status"]=="RECOVERY_REQUIRED"
        with pytest.raises((tx.RecoveryRequired,ValueError,OSError)):
            h.backup_installed(**args)
    assert h.receipt.read_bytes()==original_host
    assert (root/".install-units.json").read_bytes()==original_units

@pytest.mark.parametrize("case",["success","stale-seal","foreign-inode","missing-file",
    "tampered-archive","symlink","hardlink","wrong-mode","race"])
def test_protected_retention_seal_archive(tmp_path,monkeypatch,case):
    release=candidate_tree(tmp_path/"releases"/SOURCE["version"])
    host.prepare.seal_release(release)
    sha=host.prepare.sealed_tree_digest(release)
    ident=host.identity(release)
    required=list(svc.expected_file_paths(dedicated=True).values())
    path=host.archived_release_seal_path(tmp_path,sha)
    expected={name:hashlib.sha256((release/name).read_bytes()).hexdigest() for name in required}
    with tx.exclusive(tmp_path):
        if case=="stale-seal":
            (release/ENV_TEMPLATE).write_text("changed")
        elif case=="foreign-inode":
            ident={**ident,"inode":ident["inode"]+1}
        elif case=="missing-file":
            required.append("absent")
        elif case=="race":
            def race(source,target):
                target.write_bytes(b"foreign")
                target.chmod(0o600)
                raise FileExistsError("racing publication")
            monkeypatch.setattr(tx,"rename_noreplace",race)
        if case in ("stale-seal","foreign-inode","missing-file","race"):
            with pytest.raises((tx.RecoveryRequired,ValueError,FileExistsError)):
                host.archive_release_seal(tmp_path,release,expected_identity=ident,sha256=sha,
                    required_files=required)
            assert not list(tmp_path.glob(".install-release-seal-tmp-*"))
            if case=="race":
                assert path.read_bytes()==b"foreign"
            else:
                assert not path.exists()
            return
        assert host.archive_release_seal(tmp_path,release,expected_identity=ident,sha256=sha,
            required_files=required)==expected
        inode=path.stat().st_ino
        assert host.archive_release_seal(tmp_path,release,expected_identity=ident,sha256=sha,
            required_files=required)==expected
        assert path.stat().st_ino==inode
        if case=="success":
            shutil.rmtree(release)  # test-owned temporary tree only
            assert host.read_archived_release_seal(tmp_path,sha,required_files=required)==expected
            return
        if case=="tampered-archive":
            path.write_bytes(path.read_bytes()+b"[]\n")
        elif case=="symlink":
            alternate=tmp_path/"alternate"
            path.rename(alternate)
            path.symlink_to(alternate)
        elif case=="hardlink":
            (tmp_path/"hardlink").hardlink_to(path)
        elif case=="wrong-mode":
            path.chmod(0o644)
        with pytest.raises(tx.RecoveryRequired):
            host.read_archived_release_seal(tmp_path,sha,required_files=required)
        with pytest.raises(tx.RecoveryRequired):
            host.archive_release_seal(tmp_path,release,expected_identity=ident,sha256=sha,
                required_files=required)
        assert release.is_dir()
