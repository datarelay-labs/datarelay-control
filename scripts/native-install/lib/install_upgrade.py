"""Native upgrade preparation and version-transition state.

The original installation journal is historical authority. An upgrade
has its own protected receipt, bound to exact source and candidate
artifacts, and never treats staging as authorization to activate.
This module is internal; public CLI effects are not qualified.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import os
import tempfile
import stat

import install_transaction as tx
import install_database as database
import install_backup as backup
import install_service as services
import install_packages as packages

RECEIPT = ".install-upgrade.json"
MAX_HISTORY = 1024
PHASES = ("STAGING", "STAGED", "QUIESCING", "BACKING_UP", "BACKED_UP",
          "CONFIGURING", "CONFIGURED", "UPDATING_UNITS", "UNITS_UPDATED",
          "SWITCHING", "SWITCHED", "MIGRATING", "MIGRATED",
          "ACTIVATING", "VERIFYING", "COMMITTING", "COMPLETE", "ROLLING_BACK")
ROLLBACK_PHASES = ("QUIESCING","BACKING_UP","BACKED_UP","CONFIGURING","CONFIGURED",
    "UPDATING_UNITS","UNITS_UPDATED","SWITCHING","SWITCHED","RESTORING","RESTORED",
    "ACTIVATING","VERIFYING","COMMITTING","COMPLETE")
# Terminal failed staging does not imply that the candidate is safe to reuse.
STATUSES = ("PREPARING", "PREPARED", "RUNNING", "RECOVERY_REQUIRED",
            "ROLLED_BACK", "COMMITTED")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()


def release_identity(version, artifact_sha256):
    tx.validate_identity(version, artifact_sha256, "dedicated", "0"*64)
    return {"version": version, "artifact_sha256": artifact_sha256}


def version_order(source, target):
    for v in (source, target):
        if not isinstance(v,str) or tx.VERSION.fullmatch(v) is None:
            raise ValueError("invalid native version")
    return tuple(map(int, target.split("."))) > tuple(map(int, source.split(".")))


MAINTENANCE_STATES = {
    "current_repair": ("PUBLISHING","RECOVERY_REQUIRED","VERIFIED"),
    "runtime_repair": ("STARTING","RECOVERY_REQUIRED","VERIFIED"),
    "unit_repair": ("PUBLISHING","RECOVERY_REQUIRED","VERIFIED"),
    "restore": ("RUNNING","RECOVERY_REQUIRED","VERIFIED"),
    "retention": ("REMOVING","VERIFIED"),
}


def maintenance_binding(row):
    if row["status"] not in ("COMMITTED","ROLLED_BACK"):
        raise tx.RecoveryRequired("maintenance requires terminal upgrade")
    active=row["candidate"] if row["status"]=="COMMITTED" else row["source"]
    return {**active,"plan_sha256":row["plan_sha256"],
            "preparation_sha256":row["preparation_sha256"]}


def maintenance_records(row, *, allow_pending=()):
    """Maintenance evidence belongs to this terminal transition, not install history."""
    execution=row.get("execution",{})
    if not isinstance(execution,dict):
        raise tx.RecoveryRequired("invalid upgrade execution evidence")
    entries=execution.get("maintenance",{})
    if not isinstance(entries,dict) or set(entries)-MAINTENANCE_STATES.keys():
        raise tx.RecoveryRequired("invalid upgrade maintenance inventory")
    if entries:
        binding=maintenance_binding(row)
        pending_count=0
        for kind,item in entries.items():
            if (not isinstance(item,dict) or any(item.get(k)!=v for k,v in binding.items())
                    or item.get("status") not in MAINTENANCE_STATES[kind]):
                raise tx.RecoveryRequired("upgrade maintenance identity differs")
            if item["status"]!="VERIFIED":
                pending_count+=1
                if kind not in allow_pending or pending_count>1:
                    raise tx.RecoveryRequired("upgrade maintenance requires reconciliation")
            if kind=="current_repair" and item.get("target")!="releases/"+binding["version"]:
                raise tx.RecoveryRequired("maintenance current target differs")
            if kind=="runtime_repair" and (item.get("unit") not in (None,services.API,services.SCHEDULER)
                    or item["status"]=="VERIFIED" and item.get("unit") is not None):
                raise tx.RecoveryRequired("maintenance runtime unit differs")
            if kind=="unit_repair":
                files=item.get("files")
                if not isinstance(files,list) or any(
                        not isinstance(f,dict) or set(f)!={"before","after"}
                        or not isinstance(f["before"],dict) or not isinstance(f["after"],dict)
                        for f in files):
                    raise tx.RecoveryRequired("maintenance unit inventory missing")
            if kind=="retention":
                releases=item.get("releases")
                if (set(item)!={*binding,"status","releases"} or not isinstance(releases,list)
                        or not releases or len(releases)>MAX_HISTORY):
                    raise tx.RecoveryRequired("retention receipt inventory differs")
                seen=set()
                for release in releases:
                    if not isinstance(release,dict) or set(release)!={"version","artifact_sha256","identity","tree_sha256"}:
                        raise tx.RecoveryRequired("retention release binding differs")
                    release_identity(release["version"],release["artifact_sha256"])
                    ident=release["identity"]
                    if (release["version"] in seen or release["version"]==binding["version"]
                            or not isinstance(release["tree_sha256"],str) or not tx.DIGEST.fullmatch(release["tree_sha256"])
                            or not isinstance(ident,dict) or set(ident)!={"device","inode","uid","gid","mode"}
                            or any(type(v) is not int or v<0 for v in ident.values())
                            or ident["inode"]==0 or ident["mode"]!=0o755):
                        raise tx.RecoveryRequired("retention release evidence differs")
                    seen.add(release["version"])
            if kind=="restore":
                phases=("QUIESCING","BACKING_UP","BACKED_UP","RECREATING","RECREATED",
                    "RESTORING","RESTORED","MIGRATING","MIGRATED","ACTIVATING","VERIFYING","COMPLETE")
                phase=item.get("phase")
                head=row["candidate_head"] if row["status"]=="COMMITTED" else row["source_revision"]
                if (phase not in phases or item.get("head")!=head
                        or (phase=="COMPLETE")!=(item["status"]=="VERIFIED")
                        or not isinstance(item.get("source"),dict)
                        or (phase not in ("QUIESCING","BACKING_UP") and not isinstance(item.get("pre_restore"),dict))):
                    raise tx.RecoveryRequired("maintenance restore phase or evidence differs")
    return entries


def package_transition_directory(root,row):
    ref=row.get("preparation_sha256")
    if not isinstance(ref,str) or not tx.DIGEST.fullmatch(ref):
        raise tx.RecoveryRequired("package transition preparation missing")
    return Path(root)/(".upgrade-packages-"+ref)


def valid_package_state(value):
    return (isinstance(value,dict) and set(value)=={"status_sha256","extended_states_sha256"}
            and isinstance(value["status_sha256"],str) and tx.DIGEST.fullmatch(value["status_sha256"])
            and (value["extended_states_sha256"] is None or isinstance(value["extended_states_sha256"],str)
                 and tx.DIGEST.fullmatch(value["extended_states_sha256"])))


def validate_package_transition(row):
    effects=row.get("execution",{})
    entry=effects.get("package_transition")
    actions=row.get("package_actions",[])
    if entry is None:
        if actions and row["phase"] not in ("STAGING","STAGED","QUIESCING","BACKING_UP","BACKED_UP","ROLLING_BACK"):
            raise tx.RecoveryRequired("upgrade package evidence missing")
        if actions and row["status"]=="COMMITTED":
            raise tx.RecoveryRequired("committed package evidence missing")
        return
    if (not actions or row["operation"]!="upgrade" or not isinstance(entry,dict)
            or set(entry)!={"status","preparation_sha256","actions_sha256","proof"}
            or entry["preparation_sha256"]!=row["preparation_sha256"] or entry["actions_sha256"]!=digest(actions)
            or entry["status"] not in ("APPLYING","APPLIED")
            or row["phase"] in ("STAGING","STAGED","QUIESCING","BACKING_UP")
            or row["phase"]=="ROLLING_BACK" and not (effects.get("recovery") or effects.get("package_recovery"))
            or row["status"]=="ROLLED_BACK" and not (effects.get("recovery",{}).get("status")=="COMPLETE" or effects.get("package_recovery",{}).get("status")=="COMPLETE")):
        raise tx.RecoveryRequired("upgrade package transition identity differs")
    proof=entry["proof"]
    if entry["status"]=="APPLYING":
        if proof is not None or row["phase"]!="BACKED_UP" or row["status"] not in ("RUNNING","RECOVERY_REQUIRED"):
            raise tx.RecoveryRequired("upgrade package intent differs")
    elif (not isinstance(proof,dict) or set(proof)!={"receipt_sha256","before","after"}
            or not isinstance(proof["receipt_sha256"],str) or not tx.DIGEST.fullmatch(proof["receipt_sha256"])
            or not valid_package_state(proof["before"]) or not valid_package_state(proof["after"])
            or proof["before"]["extended_states_sha256"]!=proof["after"]["extended_states_sha256"]):
        raise tx.RecoveryRequired("upgrade package proof differs")


def package_application_proof(root,row):
    """Read canonical APT receipt, preserving the original install receipt."""
    path=tx.protected_dir(package_transition_directory(root,row))/".install-packages.json"
    receipt=tx.read_json(path)
    if (receipt.get("schema_version")!=2 or receipt.get("status")!="APPLIED"
            or receipt.get("effect_started") is not True
            or not packages.same_actions(receipt.get("actions",[]),row["package_actions"])
            or not all(receipt.get(k) is True for k in ("lock_verified","guards_restored","host_marks_verified"))
            or not valid_package_state(receipt.get("before_package_state"))
            or not valid_package_state(receipt.get("after_package_state"))
            or receipt["before_package_state"]["extended_states_sha256"]!=receipt["after_package_state"]["extended_states_sha256"]):
        raise tx.RecoveryRequired("canonical upgrade package receipt not verified")
    return {"receipt_sha256":digest(receipt),"before":receipt["before_package_state"],"after":receipt["after_package_state"]}


def verify_transition_packages(root,row,*,live=False):
    validate_package_transition(row)
    if not row.get("package_actions"):
        return True
    entry=row.get("execution",{}).get("package_transition",{})
    if (entry.get("status")!="APPLIED" or package_application_proof(root,row)!=entry["proof"]
            or live and packages.package_state()!=entry["proof"]["after"]):
        raise tx.RecoveryRequired("upgrade package evidence or live state changed")
    return True


def validate_package_recovery(row):
    effects=row.get("execution",{})
    entry=effects.get("package_recovery")
    if entry is None:
        return
    if (not isinstance(entry,dict) or set(entry)!={"status","original_phase","original_status","original_package_transition","receipt_sha256","completion"}
            or entry["status"] not in ("REVERSING","ACTIVATING","COMPLETE")
            or entry["original_phase"] not in ("BACKED_UP","CONFIGURING","CONFIGURED","UPDATING_UNITS","UNITS_UPDATED","SWITCHING","SWITCHED")
            or entry["original_status"] not in ("RUNNING","RECOVERY_REQUIRED")
            or row["operation"]!="upgrade" or row["phase"]!="ROLLING_BACK"
            or effects.get("migration_possible") is not False or effects.get("activation_possible") is not False
            or effects.get("recovery") or effects.get("active")
            or effects.get("package_transition",{}).get("status")!="APPLIED"
            or not isinstance(entry["receipt_sha256"],str) or not tx.DIGEST.fullmatch(entry["receipt_sha256"])):
        raise tx.RecoveryRequired("package recovery lineage differs")
    complete=entry["status"]=="COMPLETE"
    if row["status"]!=("ROLLED_BACK" if complete else "RECOVERY_REQUIRED") or bool(effects.get("rollback_verified"))!=complete:
        raise tx.RecoveryRequired("package recovery terminal state differs")
    if entry["status"] in ("ACTIVATING","COMPLETE") and not isinstance(effects.get("rollback_resources"),dict):
        raise tx.RecoveryRequired("package recovery reverse proof missing")
    prior_effects={k:v for k,v in effects.items() if k not in ("package_recovery","rollback_resources","rollback_verified","maintenance")}
    prior_effects["package_transition"]=entry["original_package_transition"]
    prior_effects["files"]=[f for f in effects["files"] if not f["key"].startswith("rollback:")]
    prior={**row,"status":entry["original_status"],"phase":entry["original_phase"],"execution":prior_effects}
    validate_package_transition(prior)
    if digest(prior)!=entry["receipt_sha256"]:
        raise tx.RecoveryRequired("package recovery original receipt differs")
    if complete:
        if entry["completion"]!={"source":row["source"],"revision":row["source_revision"],
                "packages_sha256":digest(effects["package_transition"]),"resources_sha256":digest(effects["rollback_resources"]),"verified":True}:
            raise tx.RecoveryRequired("package recovery completion differs")
    elif entry["completion"] is not None:
        raise tx.RecoveryRequired("premature package recovery completion")


def recover_package_transition(root,original,*,expected_receipt_sha256,confirm,writers_quiesced,admit,reverse,activate,verify,reconcile=False):
    """Retain independently verified packages, never repeat APT or change the DB."""
    if confirm!="RECOVER" or (not reconcile and writers_quiesced is not True):
        raise ValueError("RECOVER confirmation and exclusive writers required")
    chain=read_chain(root,original)
    if not chain or digest(chain[-1])!=expected_receipt_sha256:
        raise tx.RecoveryRequired("package recovery receipt differs")
    row=chain[-1]
    effects=row["execution"]
    prior=effects.get("package_transition")
    if not isinstance(prior,dict) or effects.get("migration_possible") is not False or effects.get("activation_possible") is not False:
        raise tx.RecoveryRequired("package recovery requires pre-migration effects")
    source=original
    for item in chain[:-1]:
        source=terminal_source(source,item)
    if len(chain)>1: source={**source,"history_origin":original}
    e=Execution(root,source,row)
    if reconcile:
        entry=effects.get("package_recovery",{})
        if entry.get("status")!="ACTIVATING" or row["status"]!="RECOVERY_REQUIRED":
            raise tx.RecoveryRequired("package recovery activation not eligible")
        verify_transition_packages(root,row,live=True)
    else:
        if (row["status"] not in ("RUNNING","RECOVERY_REQUIRED") or row["phase"] not in
                ("BACKED_UP","CONFIGURING","CONFIGURED","UPDATING_UNITS","UNITS_UPDATED","SWITCHING","SWITCHED")
                or effects.get("package_recovery") or effects.get("rollback_resources") or effects.get("rollback_verified")):
            raise tx.RecoveryRequired("package recovery already attempted or ineligible")
        # Only a fully APPLIED canonical receipt proves an interrupted outer
        # APPLYING journal can be reconciled. Unknown dpkg/script effects are not inferred.
        proof=package_application_proof(root,row)
        if packages.package_state()!=proof["after"] or (prior["status"]=="APPLIED" and prior["proof"]!=proof):
            raise tx.RecoveryRequired("package recovery canonical evidence differs")
        if admit(e,proof) is not True or read(root,source)!=row or package_application_proof(root,row)!=proof or packages.package_state()!=proof["after"]:
            raise tx.RecoveryRequired("package recovery admission differs")
        entry={"status":"REVERSING","original_phase":row["phase"],"original_status":row["status"],
               "original_package_transition":prior,"receipt_sha256":expected_receipt_sha256,"completion":None}
        e.save("ROLLING_BACK",status="RECOVERY_REQUIRED",package_transition={**prior,"status":"APPLIED","proof":proof},package_recovery=entry)
        resources=reverse(e)
        if not isinstance(resources,dict) or set(resources)!={"configuration","units"}:
            raise tx.RecoveryRequired("package recovery resources not confirmed")
        verify_transition_packages(root,e.row,live=True)
        entry={**entry,"status":"ACTIVATING"}
        e.save(package_recovery=entry,rollback_resources=resources)
        if activate(e) is not True:
            raise tx.RecoveryRequired("package recovery activation not confirmed")
    if verify(e) is not True or read(root,source)!=e.row:
        raise tx.RecoveryRequired("package recovery source not verified")
    verify_transition_packages(root,e.row,live=True)
    completion={"source":row["source"],"revision":row["source_revision"],
                "packages_sha256":digest(e.row["execution"]["package_transition"]),
                "resources_sha256":digest(e.row["execution"]["rollback_resources"]),"verified":True}
    e.save(status="ROLLED_BACK",rollback_verified=True,package_recovery={**entry,"status":"COMPLETE","completion":completion})
    return {"status":"RECOVERED","receipt_sha256":digest(e.row),"packages_retained":True,"automatic_replay_allowed":False}


def validate_binding(receipt, record):
    if (not isinstance(receipt,dict) or receipt.get("schema_version") != 1
            or receipt.get("operation") not in ("upgrade","rollback")
            or receipt.get("status") not in STATUSES
            or receipt.get("phase") not in (ROLLBACK_PHASES if receipt.get("operation")=="rollback" else PHASES)
            or receipt.get("source") != release_identity(record["version"],record["artifact_sha256"])
            or receipt.get("mode") != record["mode"] or receipt.get("plan_sha256") != record["plan_sha256"]
            or receipt.get("previous_sha256") != record.get("previous_sha256")):
        raise tx.RecoveryRequired("upgrade receipt identity differs")
    tx.validate_identity(record["version"],record["artifact_sha256"],record["mode"],record["plan_sha256"])
    candidate = receipt.get("candidate",{})
    if (candidate != release_identity(candidate.get("version"),candidate.get("artifact_sha256"))
            or not (version_order(candidate["version"],record["version"]) if receipt["operation"]=="rollback"
                    else version_order(record["version"],candidate["version"]))):
        raise tx.RecoveryRequired("upgrade candidate identity differs")
    if receipt["status"] == "PREPARED" and (receipt["phase"] != "STAGED" or "execution" in receipt):
        raise tx.RecoveryRequired("upgrade stage not confirmed")
    if "preparation_sha256" in receipt:
        stable = {k:v for k,v in receipt.items()
                  if k not in ("status","phase","preparation_sha256","execution")}
        if receipt["preparation_sha256"] != digest(stable):
            raise tx.RecoveryRequired("upgrade preparation digest differs")
    elif receipt["phase"] != "STAGING":
        raise tx.RecoveryRequired("upgrade preparation missing")
    if "mcp_request" in receipt or "mcp_compatibility" in receipt:
        from install_mcp_release import validate_intent, validate_staged
        if "mcp_request" not in receipt:
            raise tx.RecoveryRequired("MCP preparation intent missing")
        validate_intent(receipt)
        if "mcp_compatibility" in receipt:
            validate_staged(receipt)
            if "execution" in receipt:
                from install_mcp_switch import validate_execution
                validate_execution(receipt)
        return receipt
    if receipt["phase"] not in ("STAGING","STAGED"):
        execution = receipt.get("execution")
        if (not isinstance(execution,dict) or execution.get("schema_version") != 1
                or type(execution.get("migration_possible")) is not bool
                or not isinstance(execution.get("files"),list)):
            raise tx.RecoveryRequired("upgrade execution evidence missing")
    if receipt["status"] == "COMMITTED":
        proof = receipt.get("execution",{}).get("active")
        if (receipt["phase"] != "COMPLETE" or not isinstance(proof,dict)
                or proof.get("candidate") != candidate
                or proof.get("head") != receipt.get("candidate_head")
                or proof.get("tree_sha256") != receipt.get("candidate_tree_sha256")
                or proof.get("configuration_sha256") != receipt.get("configuration",{}).get("after_sha256")
                or proof.get("source") != receipt.get("source")
                or proof.get("plan_sha256") != receipt.get("plan_sha256")
                or proof.get("backup_receipt") != receipt["execution"].get("backup_receipt")
                or proof.get("verified") is not True
                or receipt["execution"].get("active_sha256") != digest(proof)):
            raise tx.RecoveryRequired("upgrade commit not confirmed")
    if receipt["status"] == "ROLLED_BACK" and (
            receipt["phase"] != "ROLLING_BACK" or receipt.get("execution",{}).get("rollback_verified") is not True):
        raise tx.RecoveryRequired("upgrade rollback not confirmed")
    if receipt["operation"]=="rollback":
        validate_rollback_event(receipt)
    reconciliation=receipt.get("execution",{}).get("reconciliation")
    if reconciliation is not None:
        if (receipt["operation"]!="upgrade" or receipt["status"]!="COMMITTED"
                or not isinstance(reconciliation,dict) or set(reconciliation)!={"receipt_sha256","phase","status"}
                or not isinstance(reconciliation["receipt_sha256"],str)
                or not tx.DIGEST.fullmatch(reconciliation["receipt_sha256"])
                or reconciliation["phase"] not in ("ACTIVATING","VERIFYING","COMMITTING")
                or reconciliation["status"] not in ("RUNNING","RECOVERY_REQUIRED")):
            raise tx.RecoveryRequired("upgrade reconciliation evidence differs")
        prior={**receipt,"status":reconciliation["status"],"phase":reconciliation["phase"],
            "execution":{k:v for k,v in receipt["execution"].items()
                if k not in ("active","active_sha256","reconciliation","maintenance")}}
        if (not upgrade_reconciliation_eligible(prior)
                or digest(prior)!=reconciliation["receipt_sha256"]):
            raise tx.RecoveryRequired("upgrade reconciled receipt digest differs")
    validate_package_transition(receipt)
    validate_package_recovery(receipt)
    validate_uncertain_recovery(receipt)
    maintenance_records(receipt,allow_pending=tuple(MAINTENANCE_STATES))
    return receipt


def read(root, record):
    root = tx.protected_dir(root)
    row = validate_binding(tx.read_json(root/RECEIPT), record)
    verify_linked_receipt(root,record,row)
    return row


def write(root, record, receipt):
    validate_binding(receipt,record)
    if len((json.dumps(receipt,sort_keys=True,indent=2)+"\n").encode())>65536:
        raise tx.RecoveryRequired("upgrade receipt too large")
    root = tx.protected_dir(root)
    verify_linked_receipt(root,record,receipt)
    tx.atomic_json(root/RECEIPT,receipt)


def begin(root, record, doc, *, mcp_request=None):
    """Caller holds lifecycle lock; no overwrite of prior transition."""
    root = tx.protected_dir(root)
    path = root/RECEIPT
    if path.exists() or path.is_symlink():
        raise tx.RecoveryRequired("existing upgrade requires reconciliation")
    if not version_order(record["version"],doc["version"]):
        raise ValueError("upgrade requires a strictly newer release")
    row = {"schema_version":1,"operation":"upgrade","status":"PREPARING","phase":"STAGING",
           "source":release_identity(record["version"],record["artifact_sha256"]),
           "candidate":release_identity(doc["version"],doc["artifact_sha256"]),
           "mode":record["mode"],"plan_sha256":record["plan_sha256"]}
    if mcp_request is not None:
        row["mcp_request"] = mcp_request
    write(root,record,row)
    return row


def history_path(root, sha256):
    if not isinstance(sha256,str) or not tx.DIGEST.fullmatch(sha256):
        raise tx.RecoveryRequired("invalid upgrade history reference")
    return root / (".install-upgrade-" + sha256 + ".json")


def verified_upgrade_reversal(row):
    """Accept old pre-migration reversal or explicitly completed DB recovery."""
    effects=row.get("execution",{})
    if "mcp_request" in row:
        from install_mcp_switch import validate_execution
        if row.get("status") != "ROLLED_BACK":
            return False
        validate_execution(row)
        return True
    if row.get("status")!="ROLLED_BACK" or effects.get("rollback_verified") is not True or not isinstance(effects.get("rollback_resources"),dict):
        return False
    if effects.get("recovery") is not None:
        validate_package_transition(row)
        validate_uncertain_recovery(row)
        return effects["recovery"]["status"]=="COMPLETE"
    if effects.get("package_transition"):
        validate_package_transition(row)
        validate_package_recovery(row)
        return effects.get("package_recovery",{}).get("status")=="COMPLETE"
    return effects.get("migration_possible") is False and effects.get("activation_possible") is False


def terminal_source(record, row):
    """Resolve a terminal transition's historical source, never live authority."""
    validate_binding(row, record)
    maintenance_records(row)
    if row["status"] == "COMMITTED":
        return {**record, **row["candidate"], "previous_sha256":digest(row)}
    if row["status"] == "ROLLED_BACK":
        effects = row["execution"]
        if verified_upgrade_reversal(row):
            return {**record, "previous_sha256":digest(row)}
    raise tx.RecoveryRequired("upgrade predecessor is not a verified terminal transition")


def read_chain(root, original):
    """Return oldest-first receipts from the single protected current journal.

    Archive filenames are content addresses, not a catalog or a second active
    pointer. Missing/corrupt links and nonterminal predecessors fail closed.
    Caller holds lifecycle lock; this is historical evidence, not live admission.
    """
    root = tx.protected_dir(root)
    path = root / RECEIPT
    if not path.exists() and not path.is_symlink():
        return []
    return validated_chain(root,original,tx.read_json(path))


def validated_chain(root, original, latest):
    rows = [latest]
    seen = set()
    while True:
        if not isinstance(rows[-1],dict):
            raise tx.RecoveryRequired("invalid upgrade history row")
        ref = rows[-1].get("previous_sha256")
        if ref is None:
            break
        history_path(root,ref)  # validate before using as a set member
        if len(rows) >= MAX_HISTORY or ref in seen:
            raise tx.RecoveryRequired("upgrade history limit or cycle")
        seen.add(ref)
        try:
            prior = tx.read_json(history_path(root,ref))
        except (OSError,ValueError) as exc:
            raise tx.RecoveryRequired("upgrade history unreadable") from exc
        if digest(prior)!=ref:
            raise tx.RecoveryRequired("upgrade history digest differs")
        rows.append(prior)
    rows.reverse()
    source = original
    expected_revision = expected_config = None
    versions = set()
    for i,row in enumerate(rows):
        validate_binding(row,source)
        if row["operation"]=="rollback":
            validate_rollback_lineage(rows[:i],row)
        else:
            if row["candidate"]["version"] in versions:
                raise tx.RecoveryRequired("duplicate upgrade candidate version in history")
            versions.add(row["candidate"]["version"])
        if "preparation_sha256" in row:
            if (expected_revision is not None and row["source_revision"]!=expected_revision
                    or expected_config is not None and row["configuration"]["before_sha256"]!=expected_config):
                raise tx.RecoveryRequired("upgrade historical revision or configuration lineage differs")
        if i < len(rows)-1:
            source = terminal_source(source,row)
            if row["status"]=="COMMITTED":
                expected_revision = row["candidate_head"]
                expected_config = row["configuration"]["after_sha256"]
            else:
                expected_revision = row["source_revision"]
                expected_config = row["configuration"]["before_sha256"]
    retired_releases(original,rows)
    return rows


def verify_linked_receipt(root,record,row):
    if row.get("previous_sha256") is not None:
        original = record.get("history_origin")
        if not isinstance(original,dict) or original.get("previous_sha256") is not None:
            raise tx.RecoveryRequired("linked upgrade requires original history identity")
        validated_chain(root,original,row)


def archive_terminal(root, row):
    """Publish a no-replace predecessor; retry is safe only for identical bytes."""
    ref = digest(row)
    dest = history_path(root,ref)
    if row.get("status") not in ("COMMITTED","ROLLED_BACK"):
        raise tx.RecoveryRequired("cannot archive nonterminal upgrade")
    maintenance_records(row)
    if dest.exists() or dest.is_symlink():
        if tx.read_json(dest)!=row:
            raise tx.RecoveryRequired("existing upgrade archive differs")
        tx.sync_dir(root)
        return ref
    tx.atomic_json(dest,row,replace=False)
    if tx.read_json(dest)!=row:
        raise tx.RecoveryRequired("upgrade history publication differs")
    return ref


def begin_successor(root, original, doc, *, expected_previous):
    """Internal journal primitive; caller must independently admit live source.

    Archive first, then atomically replace the current journal with a linked
    staging intent. A crash before replacement leaves the old terminal journal
    authoritative; an identical already-published archive is reusable.
    Host callers must independently admit the effective resources before
    staging or execution.
    """
    root = tx.protected_dir(root)
    chain = read_chain(root,original)
    if not chain or chain[-1]!=expected_previous or len(chain)>=MAX_HISTORY:
        raise tx.RecoveryRequired("upgrade successor predecessor differs")
    source = original
    for row in chain:
        source = terminal_source(source,row)
    source = {**source,"history_origin":original}
    if not version_order(source["version"],doc["version"]):
        raise ValueError("upgrade requires a strictly newer release")
    candidate = release_identity(doc["version"],doc["artifact_sha256"])
    if any(row["candidate"]["version"]==candidate["version"] for row in chain):
        raise tx.RecoveryRequired("candidate version already present in history")
    ref = archive_terminal(root,expected_previous)
    if tx.read_json(root/RECEIPT)!=expected_previous or ref!=source["previous_sha256"]:
        raise tx.RecoveryRequired("upgrade predecessor changed during archive")
    row = {"schema_version":1,"operation":"upgrade","status":"PREPARING","phase":"STAGING",
           "source":release_identity(source["version"],source["artifact_sha256"]),
           "candidate":candidate,"mode":source["mode"],"plan_sha256":source["plan_sha256"],
           "previous_sha256":ref}
    write(root,source,row)
    return source,row


def committed_versions(original, chain):
    """Derive newest-first committed versions from an already verified chain."""
    history = [release_identity(original["version"],original["artifact_sha256"])]
    history.extend(row["candidate"] for row in chain if row["status"]=="COMMITTED")
    # Rollback reactivates an existing version without erasing its earlier
    # commit; report each identity once, most recently activated first.
    result=[]
    for entry in reversed(history):
        if entry not in result:
            result.append(entry)
    return result


def retired_releases(original, chain, *, allow_pending=False):
    """Validate terminal retention receipts against their historical admission.

    The linked journal remains the only authority. A standalone seal archive
    or pending cleanup is not retirement evidence. Later rollback cannot
    reactivate a retired release.
    """
    retired={}
    for i,row in enumerate(chain):
        if row["source"]["version"] in retired or row["candidate"]["version"] in retired:
            raise tx.RecoveryRequired("retired release cannot be activated or used as source")
        item=row.get("execution",{}).get("maintenance",{}).get("retention")
        if item is None:
            continue
        maintenance_records(row,allow_pending=tuple(MAINTENANCE_STATES))
        versions=[v for v in committed_versions(original,chain[:i+1]) if v["version"] not in retired]
        eligible=retained_releases(versions[0],versions)["cleanup_candidates"]
        for release in item["releases"]:
            version=release["version"]
            if version in retired or release_identity(version,release["artifact_sha256"]) not in eligible:
                raise tx.RecoveryRequired("retirement outside historical retention policy")
            prior=next((r for r in reversed(chain[:i+1]) if r["status"]=="COMMITTED"
                        and r["candidate"]["version"]==version),None)
            if prior is not None and (release["identity"]!=prior["candidate_identity"]
                    or release["tree_sha256"]!=prior["candidate_tree_sha256"]):
                raise tx.RecoveryRequired("retirement historical seal differs")
            if item["status"]=="VERIFIED" or (allow_pending and i==len(chain)-1):
                retired[version]=release
    return retired


def config_transition(source_release, candidate_release, original):
    """Preserve existing assignments and add only signed new defaults.

    Existing values are never overwritten, removed or normalized. The
    canonical existing-install planner supplies the legacy salt addition.
    Never invent missing secrets or blindly install a changed database URL.
    Result contains configuration bytes in memory only; receipt contains
    hashes and key names, never values.
    """
    old = database.bootstrap_module(source_release)
    new = database.bootstrap_module(candidate_release)
    text = original.decode("utf-8")
    values = old.parse_native_env(text)
    if new.parse_native_env(text) != values:
        raise tx.RecoveryRequired("candidate environment parser differs")
    database.validate_url(values.get("DATABASE_URL"))
    for key in ("SECRET_KEY","JWT_SECRET_KEY","ENCRYPTION_KEY","GDC_PROXY_RELOAD_TOKEN"):
        if not values.get(key):
            raise tx.RecoveryRequired("existing required secret missing")
    legacy = new.plan_native_env(values, existing_install=True)
    if set(legacy) - {"GDC_PROTECTION_HASH_SALT","GDC_PROTECTION_HASH_SALT_LEGACY_ACCEPTED"}:
        raise tx.RecoveryRequired("unexpected generated configuration change")
    if set(legacy) & values.keys():
        raise tx.RecoveryRequired("existing configuration replacement refused")
    template = candidate_release/"packaging/native/env/datarelay-control.env.template"
    defaults = new.parse_native_env(template.read_text(encoding="utf-8"))
    # A template may never introduce authentication or endpoint secrets.
    forbidden = {"DATABASE_URL","SECRET_KEY","JWT_SECRET_KEY","ENCRYPTION_KEY",
                 "GDC_PROXY_RELOAD_TOKEN","GDC_SEED_ADMIN_PASSWORD",
                 "GDC_PROTECTION_HASH_SALT","GDC_PROTECTION_HASH_SALT_LEGACY_ACCEPTED"}
    if forbidden & defaults.keys():
        raise tx.RecoveryRequired("candidate defaults contain protected settings")
    additions = {k:v for k,v in defaults.items() if k not in values}
    if any(k.startswith(("LD_","PYTHON","PG")) for k in additions):
        raise tx.RecoveryRequired("unsafe candidate environment default")
    additions.update(legacy)
    updated = text
    if additions:
        if updated and not updated.endswith("\n"):
            updated += "\n"
        for key,value in sorted(additions.items()):
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*",key) or any(
                    ch in value for ch in ("\r","\n","\x00","'","\"","\\")):
                raise tx.RecoveryRequired("unsupported candidate default syntax")
            # Restrict generated values to unambiguous systemd assignments.
            if value != value.strip() or any(ch.isspace() for ch in value):
                raise tx.RecoveryRequired("ambiguous candidate default")
            updated += key+"="+value+"\n"
    if new.parse_native_env(updated) != {**values,**additions}:
        raise tx.RecoveryRequired("candidate configuration round-trip differs")
    body = updated.encode("utf-8")
    if len(body) > 65536:
        raise tx.RecoveryRequired("candidate configuration too large")
    return body, {"before_sha256":hashlib.sha256(original).hexdigest(),
                  "after_sha256":hashlib.sha256(body).hexdigest(),
                  "added_keys":sorted(additions)}


def unit_digest_transition(old, new):
    """Derive the canonical unit plan from authenticated file digests."""
    if set(old) != set(new):
        raise tx.RecoveryRequired("candidate unit inventory changed")
    return [{"kind":kind,"name":name,
             "before_sha256":old[kind,name], "after_sha256":new[kind,name]}
            for kind,name in old if old[kind,name] != new[kind,name]]


def unit_transition(source_release,candidate_release,*,dedicated,with_mcp=False):
    return unit_digest_transition(
        services.expected_file_digests(source_release,dedicated=dedicated,with_mcp=with_mcp),
        services.expected_file_digests(candidate_release,dedicated=dedicated,with_mcp=with_mcp))


def candidate_evidence(record, receipt, *, identity, tree_sha256, revision, head,
                       configuration, units, package_actions, payload_sha256=None):
    if not tx.DIGEST.fullmatch(tree_sha256):
        raise ValueError("candidate tree digest invalid")
    if not all(re.fullmatch(r"[A-Za-z0-9_]{1,64}",v) for v in (revision,head)):
        raise ValueError("candidate migration revision invalid")
    result = {**receipt,"status":"PREPARED","phase":"STAGED",
              "candidate_identity":identity,"candidate_tree_sha256":tree_sha256,
              "source_revision":revision,"candidate_head":head,
              "configuration":configuration,"units":units,"package_actions":package_actions}
    if payload_sha256 is not None:
        if not isinstance(payload_sha256,str) or not tx.DIGEST.fullmatch(payload_sha256):
            raise ValueError("candidate payload inventory digest invalid")
        result["candidate_payload_sha256"] = payload_sha256
    # Bind all immutable readiness facts; the transition cannot silently
    # substitute a different staged tree, configuration plan or DB head.
    result["preparation_sha256"] = digest({k:v for k,v in result.items()
                                           if k not in ("status","phase")})
    return validate_binding(result,record)


def verify_prepared(root, record, *, candidate, identity, tree_sha256,
                    configuration, units, package_actions, revision, head, payload_sha256=None):
    row = read(root,record)
    if row["status"] != "PREPARED":
        raise tx.RecoveryRequired("upgrade not prepared")
    if (row["candidate"] != candidate or row["candidate_identity"] != identity
            or row["candidate_tree_sha256"] != tree_sha256
            or row.get("candidate_payload_sha256") != payload_sha256
            or row["configuration"] != configuration or row["units"] != units
            or row["package_actions"] != package_actions
            or row["source_revision"] != revision or row["candidate_head"] != head):
        raise tx.RecoveryRequired("prepared upgrade evidence changed")
    return row


def retained_releases(current, history):
    """Pure retention plan, not filesystem deletion.

    Only explicitly committed version identities are eligible; unknown
    directories must never be removed based on lexical version ordering.
    A rollback receipt may reference older releases; callers must protect
    every still-needed recovery target before any cleanup.
    """
    tx.validate_identity(current["version"],current["artifact_sha256"],"dedicated","0"*64)
    seen = {current["version"]:current["artifact_sha256"]}
    previous = []
    for entry in history: # newest first, from verified lifecycle history
        release_identity(entry["version"],entry["artifact_sha256"])
        if entry["version"] in seen:
            if seen[entry["version"]] != entry["artifact_sha256"]:
                raise tx.RecoveryRequired("conflicting retained release identity")
            continue
        seen[entry["version"]] = entry["artifact_sha256"]
        previous.append(entry)
    return {"keep":[current,*previous[:2]],"cleanup_candidates":previous[2:]}


def upgrade_backup_receipt(directory, prepared, archived):
    """Bind a verified safety backup to exactly one upgrade preparation.

    No database effects here. Require a full configuration archive and
    exact pre-upgrade env digest. Native backup checksum is not publisher
    provenance; the operator must control the protected backup directory.
    """
    if prepared.get("operation")!="upgrade" or prepared.get("status") != "PREPARED" or prepared.get("phase") != "STAGED":
        raise tx.RecoveryRequired("upgrade preparation not confirmed")
    source = prepared["source"]
    validate_binding(prepared,{**source,"mode":prepared["mode"],"plan_sha256":prepared["plan_sha256"],
        "previous_sha256":prepared.get("previous_sha256")})
    name = archived["dump"]["name"]
    actual = backup.verify_backup(directory,name,mode=prepared["mode"])
    if (actual != archived or any(actual.get(k)!=v for k,v in source.items())
            or actual["revision"] != prepared["source_revision"]
            or actual["config"] is None):
        raise tx.RecoveryRequired("pre-upgrade backup identity differs")
    files = backup.read_config_tar(directory,actual["config"]["name"],actual["config"])
    env_hash = hashlib.sha256(files["etc/datarelay-control/datarelay-control.env"]).hexdigest()
    if env_hash != prepared["configuration"]["before_sha256"]:
        raise tx.RecoveryRequired("pre-upgrade backup configuration differs")
    timestamp = name.removeprefix("gdc-postgres-").removesuffix(".dump")
    label = f"upgrade-{source['version']}-to-{prepared['candidate']['version']}-{timestamp}.json"
    row = {"schema_version":1,"kind":"native_upgrade_backup","source":source,
           "candidate":prepared["candidate"],"mode":prepared["mode"],
           "plan_sha256":prepared["plan_sha256"],
           "preparation_sha256":prepared["preparation_sha256"],
           "revision":actual["revision"],"backup":actual}
    return label,row


def publish_upgrade_backup(directory, prepared, archived):
    """Publish receipt last, atomically no-replace in pinned backup directory."""
    name,row = upgrade_backup_receipt(directory,prepared,archived)
    # Temporary private file in the same directory; publish only complete
    # metadata. A crash can leave an unreferenced temp, never a false receipt.
    fd,path = tempfile.mkstemp(prefix=".upgrade-receipt-",dir=f"/proc/self/fd/{directory}")
    temp = Path(path).name
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write((json.dumps(row,sort_keys=True,indent=2)+"\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temp,name,src_dir_fd=directory,dst_dir_fd=directory,follow_symlinks=False)
        os.unlink(temp,dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temp,dir_fd=directory)
        except FileNotFoundError:
            pass
    return name,row


def verify_upgrade_backup(directory,name,prepared):
    if not isinstance(name,str) or not re.fullmatch(
            r"upgrade-[0-9]+\.[0-9]+\.[0-9]+-to-[0-9]+\.[0-9]+\.[0-9]+-[0-9]{8}T[0-9]{6}Z\.json",name):
        raise ValueError("invalid upgrade backup receipt name")
    stored = json.loads(backup.small_file(directory,name))
    if not isinstance(stored,dict) or not isinstance(stored.get("backup"),dict):
        raise tx.RecoveryRequired("invalid upgrade backup receipt")
    expected_name,expected = upgrade_backup_receipt(directory,prepared,stored["backup"])
    if expected_name != name or expected != stored:
        raise tx.RecoveryRequired("upgrade backup receipt differs")
    return stored


def rollback_ancestors(chain):
    """Track the currently active ancestry without discarding audit history."""
    stack=[]
    for index,row in enumerate(chain):
        if row["status"]!="COMMITTED":
            continue
        if row["operation"]=="upgrade":
            stack.append((index,row))
        else:
            ref=row["rollback_plan"]["selected_transition_sha256"]
            matches=[i for i,(_,prior) in enumerate(stack) if digest(prior)==ref]
            if len(matches)!=1:
                raise tx.RecoveryRequired("rollback ancestry differs")
            stack=stack[:matches[0]]
    return stack


def validate_rollback_lineage(prior,row):
    plan=row["rollback_plan"]
    if not prior or digest(prior[-1])!=plan["current_history_sha256"]:
        raise tx.RecoveryRequired("rollback predecessor differs")
    active=next((r for r in reversed(prior) if r["status"]=="COMMITTED"),None)
    if active is not None and active.get("candidate_payload_sha256")!=plan["source_payload_sha256"]:
        raise tx.RecoveryRequired("rollback source inventory lineage differs")
    index,selected=rollback_selection(prior,plan["backup_receipt"]["name"])
    target=next((r for r in reversed(prior[:index]) if r["status"]=="COMMITTED"),None)
    if target is not None and (target["candidate"]!=row["candidate"]
            or target["candidate_identity"]!=row["candidate_identity"]
            or target["candidate_tree_sha256"]!=row["candidate_tree_sha256"]
            or target.get("candidate_payload_sha256")!=row["candidate_payload_sha256"]):
        raise tx.RecoveryRequired("rollback target seal lineage differs")
    if (digest(selected)!=plan["selected_transition_sha256"]
            or selected["preparation_sha256"]!=plan["preparation_sha256"]
            or selected["source"]!=row["candidate"]
            or selected["source_revision"]!=row["candidate_head"]
            or selected["configuration"]["before_sha256"]!=row["configuration"]["after_sha256"]
            or selected["execution"]["backup_receipt"]!=plan["backup_receipt"]):
        raise tx.RecoveryRequired("rollback selected transition differs")


def rollback_fingerprint(value):
    return (isinstance(value,dict) and set(value)=={"name","bytes","sha256"}
        and isinstance(value["name"],str) and Path(value["name"]).name==value["name"]
        and type(value["bytes"]) is int and value["bytes"]>0
        and isinstance(value["sha256"],str) and tx.DIGEST.fullmatch(value["sha256"]) is not None)


def rollback_archive_shape(archive):
    if (not isinstance(archive,dict) or archive.get("kind")!="native_postgres_backup"
            or archive.get("schema_version")!=1 or not rollback_fingerprint(archive.get("dump"))
            or not rollback_fingerprint(archive.get("config"))):
        return False
    name=archive["dump"]["name"]
    return (backup.DUMP.fullmatch(name) is not None
            and archive["config"]["name"]==name.removesuffix(".dump")+".config.tar")


def validate_rollback_event(row):
    """Validate immutable plan and durable execution evidence, not live effects."""
    plan=row.get("rollback_plan")
    if not isinstance(plan,dict):
        raise tx.RecoveryRequired("rollback plan missing")
    bound={k:v for k,v in plan.items() if k!="rollback_plan_sha256"}
    if (plan.get("schema_version")!=1 or plan.get("operation")!="rollback_plan"
            or plan.get("status")!="PLANNED" or plan.get("rollback_plan_sha256")!=digest(bound)
            or plan.get("requires_confirmation")!="ROLLBACK" or plan.get("requires_exclusive_writers") is not True
            or plan.get("external_empty_target_required") is not (row["mode"]=="external")
            or row["status"] not in ("RUNNING","RECOVERY_REQUIRED","COMMITTED")
            or not row.get("previous_sha256") or row.get("package_actions")!=[]):
        raise tx.RecoveryRequired("rollback plan binding differs")
    pairs={"source":"source","candidate":"target","mode":"mode","plan_sha256":"plan_sha256",
        "previous_sha256":"current_history_sha256","source_revision":"source_revision",
        "candidate_head":"target_revision","candidate_identity":"target_identity",
        "candidate_tree_sha256":"target_tree_sha256","candidate_payload_sha256":"target_payload_sha256",
        "configuration":"configuration","units":"units"}
    if any(k not in row or v not in plan or row[k]!=plan[v] for k,v in pairs.items()):
        raise tx.RecoveryRequired("rollback immutable plan differs")
    for key in ("current_history_sha256","selected_transition_sha256","preparation_sha256",
                "target_tree_sha256","target_payload_sha256","source_payload_sha256"):
        if not isinstance(plan.get(key),str) or not tx.DIGEST.fullmatch(plan[key]):
            raise tx.RecoveryRequired("rollback plan digest missing")
    directory=plan.get("backup_directory_identity")
    if (not isinstance(directory,dict) or set(directory)!={"device","inode","uid","gid","mode"}
            or any(type(v) is not int or v<0 for v in directory.values()) or directory["inode"]==0):
        raise tx.RecoveryRequired("rollback backup directory identity invalid")
    archive=plan.get("archive")
    ref=plan.get("backup_receipt")
    if (not rollback_archive_shape(archive) or not isinstance(ref,dict)
            or any(archive.get(k)!=v for k,v in row["candidate"].items())
            or archive.get("mode")!=row["mode"] or archive.get("revision")!=row["candidate_head"]
            or not isinstance(archive.get("config"),dict) or not isinstance(archive.get("dump"),dict)):
        raise tx.RecoveryRequired("rollback archive identity differs")
    effects=row["execution"]
    phase=ROLLBACK_PHASES.index(row["phase"])
    if row["mode"]=="dedicated":
        initial=plan.get("database_identity")
        if (not isinstance(initial,dict) or "sessions" in initial
                or type(initial.get("database_oid")) is not int or initial["database_oid"]<=0
                or not isinstance(initial.get("system_identifier"),str)
                or not re.fullmatch(r"[0-9]+",initial["system_identifier"])):
            raise tx.RecoveryRequired("rollback database identity missing")
        after=effects.get("database_after")
        if after is not None:
            if (phase<ROLLBACK_PHASES.index("RESTORING") or not isinstance(after,dict)
                    or set(after)!=set(initial)|{"sessions"} or after["sessions"]!=0
                    or any(after[k]!=v for k,v in initial.items() if k!="database_oid")
                    or type(after["database_oid"]) is not int or after["database_oid"]<=0
                    or after["database_oid"]==initial["database_oid"]):
                raise tx.RecoveryRequired("rollback recreated database identity differs")
        if phase>=ROLLBACK_PHASES.index("RESTORED") and after is None:
            raise tx.RecoveryRequired("rollback recreated database identity missing")
    external=plan.get("external_dba_handoff",False)
    if type(external) is not bool or external and (row["mode"]!="external"
            or not backup.valid_external_rollback_identity(plan.get("database_identity"))):
        raise tx.RecoveryRequired("external rollback handoff identity differs")
    handoff=effects.get("external_handoff")
    if external:
        if phase>=ROLLBACK_PHASES.index("BACKED_UP"):
            expected={"plan_sha256":plan["rollback_plan_sha256"],
                "database_identity":plan["database_identity"],
                "backup_receipt":effects.get("backup_receipt"),"status":"AWAITING_DBA"}
            if handoff!=expected:
                raise tx.RecoveryRequired("external rollback handoff evidence differs")
        elif handoff is not None:
            raise tx.RecoveryRequired("external rollback handoff premature")
        if phase>=ROLLBACK_PHASES.index("CONFIGURING"):
            if effects.get("external_empty_verified")!={"handoff_sha256":digest(handoff),
                    "database_identity":plan["database_identity"]}:
                raise tx.RecoveryRequired("external empty-target admission missing")
        elif effects.get("external_empty_verified") is not None:
            raise tx.RecoveryRequired("external empty-target admission premature")
    elif handoff is not None or effects.get("external_empty_verified") is not None:
        raise tx.RecoveryRequired("unexpected external handoff evidence")
    if (effects.get("migration_possible") is not False
            or effects.get("restore_possible") is not (phase>=ROLLBACK_PHASES.index("RESTORING"))
            or effects.get("activation_possible") is not (phase>=ROLLBACK_PHASES.index("ACTIVATING"))):
        raise tx.RecoveryRequired("rollback effect intent differs")
    if phase>=ROLLBACK_PHASES.index("BACKED_UP"):
        safety=effects.get("backup_receipt")
        if (not isinstance(safety,dict) or not rollback_archive_shape(safety.get("archive"))
                or safety["archive"]["dump"]["name"]==archive["dump"]["name"]
                or any(safety["archive"].get(k)!=v for k,v in row["source"].items())
                or safety["archive"].get("mode")!=row["mode"]
                or safety["archive"].get("revision")!=(row["source_revision"] if row["mode"]=="dedicated" or external else None)
                or not isinstance(safety["archive"].get("config"),dict)
                or not isinstance(safety.get("receipt_sha256"),str) or not tx.DIGEST.fullmatch(safety["receipt_sha256"])):
            raise tx.RecoveryRequired("rollback safety backup evidence missing")
        if row["mode"]=="dedicated" and safety.get("database_before")!={**plan["database_identity"],"sessions":0}:
            raise tx.RecoveryRequired("rollback safety database identity differs")
        if external and safety.get("database_before")!=plan["database_identity"]:
            raise tx.RecoveryRequired("external safety database identity differs")
    configuration=row["configuration"]
    units=row["units"]
    if not isinstance(configuration,dict) or not isinstance(units,list):
        raise tx.RecoveryRequired("rollback file plan invalid")
    expected={}
    if configuration.get("before_sha256")!=configuration.get("after_sha256"):
        expected["configuration"]=configuration
    for unit in units:
        if not isinstance(unit,dict) or unit.get("kind") not in ("unit","tmpfiles") or not isinstance(unit.get("name"),str):
            raise tx.RecoveryRequired("rollback unit plan invalid")
        key="unit:"+unit["kind"]+":"+unit["name"]
        if key in expected:
            raise tx.RecoveryRequired("duplicate rollback file plan")
        expected[key]=unit
    for change in [configuration,*units]:
        if any(not isinstance(change.get(k),str) or not tx.DIGEST.fullmatch(change[k])
                for k in ("before_sha256","after_sha256")):
            raise tx.RecoveryRequired("rollback file plan digest missing")
    observed={}
    for item in effects["files"]:
        if not isinstance(item,dict) or not isinstance(item.get("key"),str):
            raise tx.RecoveryRequired("rollback file evidence invalid")
        key=item["key"]
        change=expected.get(key)
        start="CONFIGURING" if key=="configuration" else "UPDATING_UNITS"
        done="CONFIGURED" if key=="configuration" else "UNITS_UPDATED"
        if (change is None or key in observed or phase<ROLLBACK_PHASES.index(start)
                or not isinstance(item.get("before"),dict)
                or item["before"].get("sha256")!=change["before_sha256"]
                or item.get("after_sha256")!=change["after_sha256"]
                or item.get("status") not in ("PUBLISHING","PUBLISHED")
                or phase>=ROLLBACK_PHASES.index(done) and item["status"]!="PUBLISHED"):
            raise tx.RecoveryRequired("rollback file evidence differs")
        observed[key]=item
    required={key for key in expected if phase>=ROLLBACK_PHASES.index(
        "CONFIGURED" if key=="configuration" else "UNITS_UPDATED")}
    if not required<=observed.keys():
        raise tx.RecoveryRequired("rollback file publication missing")
    if phase>=ROLLBACK_PHASES.index("RESTORED"):
        if effects.get("restored")!={"archive":archive["dump"],"revision":row["candidate_head"]}:
            raise tx.RecoveryRequired("rollback restore evidence missing")
    if (row["phase"]=="COMPLETE")!=(row["status"]=="COMMITTED"):
        raise tx.RecoveryRequired("rollback completion differs")


def rollback_selection(chain,receipt_name=None):
    """Select a committed transition from already validated history.

    A selection is not approval or authority to restore data. Staged or
    unresolved history is refused; a recovery of uncertain effects needs
    its own admission path. A named archive is never an arbitrary path.
    """
    if not chain or chain[-1]["status"] not in ("COMMITTED","ROLLED_BACK"):
        raise tx.RecoveryRequired("rollback requires settled active history")
    for row in chain:
        maintenance_records(row)
    candidates=rollback_ancestors(chain)
    if not candidates:
        raise tx.RecoveryRequired("no committed upgrade rollback target")
    if receipt_name is None:
        selected=candidates[-1]
    else:
        matches=[(index,row) for index,row in candidates
            if isinstance(row["execution"].get("backup_receipt"),dict)
            and row["execution"]["backup_receipt"].get("name")==receipt_name]
        if len(matches)!=1:
            raise tx.RecoveryRequired("rollback receipt not uniquely bound to committed history")
        selected=matches[0]
    index,row=selected
    ref=row["execution"].get("backup_receipt")
    if (not isinstance(ref,dict) or not isinstance(ref.get("name"),str)
            or not re.fullmatch(r"upgrade-[0-9]+\.[0-9]+\.[0-9]+-to-[0-9]+\.[0-9]+\.[0-9]+-[0-9]{8}T[0-9]{6}Z\.json",ref["name"])
            or not isinstance(ref.get("sha256"),str) or not tx.DIGEST.fullmatch(ref["sha256"])):
        raise tx.RecoveryRequired("rollback receipt binding missing")
    return index,row


def verified_rollback_archive(directory,row):
    """Authenticate exactly the pre-upgrade archive named by the execution."""
    ref=row["execution"]["backup_receipt"]
    receipt=verify_upgrade_backup(directory,ref["name"],prepared_view(row))
    if backup.fingerprint(directory,ref["name"])["sha256"]!=ref["sha256"]:
        raise tx.RecoveryRequired("rollback receipt fingerprint differs")
    config=receipt["backup"]["config"]
    files=backup.read_config_tar(directory,config["name"],config)
    return receipt,files


def uncertain_upgrade_recovery_plan(root, original, directory, *, expected_receipt_sha256):
    """Inspect a pending DB-effect transition; never authorize or execute recovery.

    Caller holds the existing lifecycle lock and pins the backup directory.
    The archive is the pre-upgrade point, not proof of the live database.
    """
    chain = read_chain(root, original)
    if not chain:
        raise tx.RecoveryRequired("upgrade receipt missing")
    row = chain[-1]
    effects = row.get("execution", {})
    phases = ("MIGRATING", "MIGRATED", "ACTIVATING", "VERIFYING", "COMMITTING")
    phase = effects.get("failed_phase", row["phase"])
    if (row["operation"] != "upgrade" or row["status"] not in ("RUNNING", "RECOVERY_REQUIRED")
            or effects.get("migration_possible") is not True
            or row["phase"] not in (*phases, "ROLLING_BACK")
            or phase not in phases or effects.get("rollback_verified") or effects.get("rollback_resources")
            or effects.get("active") or effects.get("maintenance") or effects.get("recovery")):
        raise tx.RecoveryRequired("pending database effects not admitted for recovery planning")
    if digest(row) != expected_receipt_sha256:
        raise tx.RecoveryRequired("recovery receipt changed")
    ref = effects.get("backup_receipt")
    if (not isinstance(ref, dict) or not isinstance(ref.get("name"), str)
            or not isinstance(ref.get("sha256"), str) or not tx.DIGEST.fullmatch(ref["sha256"])):
        raise tx.RecoveryRequired("recovery archive binding missing")
    archive, _ = verified_rollback_archive(directory, row)
    before = ref.get("database_before")
    identity_recorded = recovery_database_identity(row["mode"], before)
    if read_chain(root, original) != chain:
        raise tx.RecoveryRequired("recovery receipt changed during planning")
    plan = {"schema_version": 1, "kind": "uncertain_upgrade_recovery",
            "status": "REQUIRES_EXPLICIT_RECOVERY", "receipt_sha256": expected_receipt_sha256,
            "source": row["source"], "candidate": row["candidate"], "mode": row["mode"],
            "failed_phase": phase, "source_revision": row["source_revision"],
            "candidate_head": row["candidate_head"],
            "archive": {"name": ref["name"], "sha256": ref["sha256"],
                        "dump": archive["backup"]["dump"], "config": archive["backup"]["config"]},
            "database_identity_recorded": bool(identity_recorded),
            "live_database_verified": False, "writers_excluded": False,
            "recovery_authorized": False, "automatic_replay_allowed": False}
    return {**plan, "recovery_plan_sha256": digest(plan)}


def recovery_database_identity(mode, value):
    if mode == "external":
        return backup.valid_external_rollback_identity(value)
    return (isinstance(value, dict) and isinstance(value.get("system_identifier"), str)
            and re.fullmatch(r"[0-9]+", value["system_identifier"]) is not None
            and type(value.get("database_oid")) is int and value["database_oid"] > 0
            and type(value.get("sessions")) is int and value["sessions"] == 0)


def validate_uncertain_recovery(row):
    """Validate durable preparation without converting uncertain effects to success."""
    effects = row.get("execution", {})
    if not isinstance(effects, dict):
        raise tx.RecoveryRequired("invalid upgrade recovery evidence")
    entry = effects.get("recovery")
    if entry is None:
        return
    finalizing = isinstance(entry,dict) and entry.get("status") in ("REVERSING", "ACTIVATING", "COMPLETE")
    complete = finalizing and entry["status"]=="COMPLETE"
    if (row["operation"] != "upgrade" or row["status"] != ("ROLLED_BACK" if complete else "RECOVERY_REQUIRED")
            or not isinstance(entry, dict) or set(entry)-{"restore", "original_phase", "completion"} != {"schema_version", "status", "original_status",
                "receipt_sha256", "plan_sha256", "database_identity", "revision", "safety"}
            or entry["schema_version"] != 1 or entry["status"] not in ("BACKING_UP", "BACKED_UP", "RESTORING", "RESTORED", "REVERSING", "ACTIVATING", "COMPLETE")
            or entry["original_status"] not in ("RUNNING", "RECOVERY_REQUIRED")
            or (row["phase"]!="ROLLING_BACK" if finalizing else row["phase"] not in ("MIGRATING", "MIGRATED", "ACTIVATING", "VERIFYING", "COMMITTING"))
            or effects.get("migration_possible") is not True or bool(effects.get("rollback_verified"))!=complete
            or effects.get("active") or (effects.get("maintenance") and not complete)
            or entry["revision"] not in (row["source_revision"], row["candidate_head"])
            or not recovery_database_identity(row["mode"], entry["database_identity"])
            or not isinstance(effects.get("backup_receipt"), dict)
            or entry["database_identity"] != effects["backup_receipt"].get("database_before")
            or any(not isinstance(entry[k], str) or not tx.DIGEST.fullmatch(entry[k])
                   for k in ("receipt_sha256", "plan_sha256"))):
        raise tx.RecoveryRequired("uncertain recovery admission differs")
    prior_effects = {k:v for k,v in effects.items() if k not in ("recovery", "rollback_resources", "rollback_verified", "maintenance")}
    if finalizing:
        if entry.get("original_phase") not in ("MIGRATING", "MIGRATED", "ACTIVATING", "VERIFYING", "COMMITTING"):
            raise tx.RecoveryRequired("uncertain recovery original phase missing")
        prior_effects["files"]=[f for f in effects["files"] if not f["key"].startswith("rollback:")]
        if entry["status"] in ("ACTIVATING", "COMPLETE") and not isinstance(effects.get("rollback_resources"),dict):
            raise tx.RecoveryRequired("uncertain recovery reverse evidence missing")
    elif ("original_phase" in entry or "rollback_resources" in effects or
            any(f["key"].startswith("rollback:") for f in effects["files"])):
        raise tx.RecoveryRequired("premature uncertain recovery reverse evidence")
    prior = {**row, "status": entry["original_status"], "phase":entry.get("original_phase",row["phase"]),
             "execution": prior_effects}
    # Preserve an explicitly recorded false flag in the original receipt.
    if not finalizing and "rollback_verified" in effects:
        prior_effects["rollback_verified"]=effects["rollback_verified"]
    if digest(prior) != entry["receipt_sha256"]:
        raise tx.RecoveryRequired("uncertain recovery original receipt differs")
    restored = entry.get("restore")
    if entry["status"] == "RESTORED" or finalizing:
        if not valid_uncertain_restore_proof(row, restored):
            raise tx.RecoveryRequired("uncertain restore proof differs")
    elif restored is not None:
        raise tx.RecoveryRequired("premature uncertain restore proof")
    if complete:
        expected={"source":row["source"],"revision":row["source_revision"],
                  "resources_sha256":digest(effects["rollback_resources"]),
                  "restore_sha256":digest(restored),"verified":True}
        if entry.get("completion")!=expected:
            raise tx.RecoveryRequired("uncertain recovery completion proof differs")
    elif "completion" in entry:
        raise tx.RecoveryRequired("premature uncertain recovery completion")
    safety = entry["safety"]
    if entry["status"] == "BACKING_UP":
        if safety is not None:
            raise tx.RecoveryRequired("premature recovery safety evidence")
        return
    if (not isinstance(safety, dict) or set(safety) != {"archive", "receipt_sha256"}
            or not isinstance(safety["receipt_sha256"], str) or not tx.DIGEST.fullmatch(safety["receipt_sha256"])
            or not rollback_archive_shape(safety["archive"]) or safety["archive"].get("mode") != row["mode"]
            or safety["archive"].get("revision") != entry["revision"]
            or any(safety["archive"].get(k) != v for k,v in row["candidate"].items())):
        raise tx.RecoveryRequired("uncertain recovery safety evidence differs")


def prepare_uncertain_recovery(root, original, directory, *, expected_receipt_sha256,
                               expected_plan_sha256, confirm, writers_quiesced, admit, capture):
    """Explicit stopped-host safety-backup boundary; never restore or replay effects.

    Caller owns the lifecycle lock, the pinned backup directory, and supplies
    concrete resource/DB/writer verification and canonical backup adapters.
    A failed or interrupted capture remains pending, never implicitly retried.
    """
    if confirm != "RECOVER" or writers_quiesced is not True:
        raise ValueError("RECOVER confirmation and exclusive writers required")
    plan = uncertain_upgrade_recovery_plan(root, original, directory,
                                           expected_receipt_sha256=expected_receipt_sha256)
    if plan["recovery_plan_sha256"] != expected_plan_sha256 or not plan["database_identity_recorded"]:
        raise tx.RecoveryRequired("uncertain recovery approved plan or historical identity differs")
    chain = read_chain(root, original)
    row = chain[-1]
    if digest(row) != expected_receipt_sha256 or row["phase"] == "ROLLING_BACK":
        raise tx.RecoveryRequired("uncertain recovery file reversal requires separate assessment")
    source = original
    for prior in chain[:-1]:
        source = terminal_source(source, prior)
    if len(chain) > 1:
        source = {**source, "history_origin": original}
    e = Execution(root, source, row)
    live = admit(e)
    if (not isinstance(live, dict) or set(live) != {"database_identity", "revision"}
            or not recovery_database_identity(row["mode"], live["database_identity"])
            or live["database_identity"] != row["execution"]["backup_receipt"]["database_before"]
            or live["revision"] not in (row["source_revision"], row["candidate_head"])):
        raise tx.RecoveryRequired("uncertain recovery live identity or revision differs")
    if read(root, source) != row:
        raise tx.RecoveryRequired("uncertain recovery receipt changed during admission")
    entry = {"schema_version": 1, "status": "BACKING_UP", "original_status": row["status"],
             "receipt_sha256": expected_receipt_sha256, "plan_sha256": expected_plan_sha256,
             **live, "safety": None}
    e.save(status="RECOVERY_REQUIRED", recovery=entry)
    def unchanged():
        if read(root, source) != e.row or admit(e) != live:
            raise tx.RecoveryRequired("uncertain recovery source changed during capture")
        verified_rollback_archive(directory, row)
        return True
    unchanged()
    archive = capture(e, live, unchanged)
    unchanged()
    if (not rollback_archive_shape(archive) or archive.get("revision") != live["revision"]
            or any(archive.get(k) != v for k,v in row["candidate"].items())
            or archive["dump"]["name"] == plan["archive"]["dump"]["name"]
            or backup.verify_backup(directory, archive["dump"]["name"], mode=row["mode"]) != archive):
        raise tx.RecoveryRequired("uncertain recovery safety archive differs")
    _, original_files = verified_rollback_archive(directory, row)
    config = archive["config"]
    captured_files = backup.read_config_tar(directory, config["name"], config)
    env_key = "etc/datarelay-control/datarelay-control.env"
    if (hashlib.sha256(captured_files[env_key]).hexdigest() != row["configuration"]["after_sha256"]
            or any(captured_files[k] != original_files[k] for k in original_files if k != env_key)):
        raise tx.RecoveryRequired("uncertain recovery safety configuration differs")
    safety = {"archive": archive,
              "receipt_sha256": backup.fingerprint(directory, archive["dump"]["name"]+".native.json")["sha256"]}
    e.save(recovery={**entry, "status": "BACKED_UP", "safety": safety})
    return {"status": "AWAITING_EXPLICIT_RESTORE", "receipt_sha256": digest(e.row),
            "safety": safety, "automatic_replay_allowed": False}


def valid_uncertain_restore_proof(row, proof):
    """Record physical identity and archive/revision verification, not live authority."""
    entry = row["execution"]["recovery"]
    if (not isinstance(proof,dict) or set(proof)!={"archive", "revision", "database_identity"}
            or not rollback_fingerprint(proof["archive"])
            or proof["revision"]!=row["source_revision"]
            or not recovery_database_identity(row["mode"],proof["database_identity"])):
        return False
    before, after = entry["database_identity"], proof["database_identity"]
    if row["mode"]=="external":
        return before==after
    return (set(before)==set(after) and before["database_oid"]!=after["database_oid"]
            and all(after[k]==v for k,v in before.items() if k!="database_oid"))


def verify_uncertain_recovery_archives(directory,row):
    """Recheck both retained recovery points against the durable handoff."""
    entry=row["execution"]["recovery"]
    original,files=verified_rollback_archive(directory,row)
    safety=entry["safety"]
    archive=safety["archive"]
    name=archive["dump"]["name"]
    if (name==original["backup"]["dump"]["name"]
            or backup.verify_backup(directory,name,mode=row["mode"])!=archive
            or backup.fingerprint(directory,name+".native.json")["sha256"]!=safety["receipt_sha256"]):
        raise tx.RecoveryRequired("uncertain recovery safety archive changed")
    cfg=archive["config"]
    captured=backup.read_config_tar(directory,cfg["name"],cfg)
    env_key="etc/datarelay-control/datarelay-control.env"
    if (hashlib.sha256(captured[env_key]).hexdigest()!=row["configuration"]["after_sha256"]
            or any(captured[k]!=files[k] for k in files if k!=env_key)):
        raise tx.RecoveryRequired("uncertain recovery safety configuration changed")
    if entry.get("restore") is not None and entry["restore"]["archive"]!=original["backup"]["dump"]:
        raise tx.RecoveryRequired("uncertain recovery restored archive differs")
    return original["backup"]


def restore_uncertain_recovery_database(root, original, directory, *, expected_receipt_sha256,
                                        confirm, writers_quiesced, admit, restore, verify):
    """Execute a single explicitly authorized database restore after safety capture.

    Concrete adapters verify stopped resources, continuous writer exclusion,
    physical identity and exact empty target. RESTORING is irreversible intent;
    interruption cannot be retried by this entry point. No file or runtime
    activation and no terminal lifecycle authority are granted here.
    """
    if confirm!="RESTORE" or writers_quiesced is not True:
        raise ValueError("RESTORE confirmation and exclusive writers required")
    chain=read_chain(root,original)
    if not chain:
        raise tx.RecoveryRequired("uncertain recovery handoff missing")
    row=chain[-1]
    entry=row.get("execution",{}).get("recovery",{})
    if (row["status"]!="RECOVERY_REQUIRED" or entry.get("status")!="BACKED_UP"
            or digest(row)!=expected_receipt_sha256):
        raise tx.RecoveryRequired("uncertain recovery handoff changed or already attempted")
    archive=verify_uncertain_recovery_archives(directory,row)
    source=original
    for prior in chain[:-1]:
        source=terminal_source(source,prior)
    if len(chain)>1:
        source={**source,"history_origin":original}
    e=Execution(root,source,row)
    if admit(e)!=entry["database_identity"] or read(root,source)!=row:
        raise tx.RecoveryRequired("uncertain recovery pre-restore identity changed")
    e.save(recovery={**entry,"status":"RESTORING"})
    proof=restore(e,archive)
    if (not valid_uncertain_restore_proof(e.row,proof) or proof["archive"]!=archive["dump"]
            or verify(e,proof) is not True or verify_uncertain_recovery_archives(directory,e.row)!=archive):
        raise tx.RecoveryRequired("uncertain recovery restore verification failed")
    e.save(recovery={**entry,"status":"RESTORED","restore":proof})
    return {"status":"AWAITING_RESOURCE_RECOVERY","receipt_sha256":digest(e.row),
            "restore":proof,"automatic_replay_allowed":False}


def complete_uncertain_recovery(root,original,directory,*,expected_receipt_sha256,confirm,
                                writers_quiesced,admit,reverse,activate,verify):
    """Reverse verified resources after DB restore; never replay uncertain effects."""
    if confirm!="RECOVER" or writers_quiesced is not True:
        raise ValueError("RECOVER confirmation and exclusive writers required")
    chain=read_chain(root,original)
    if not chain:
        raise tx.RecoveryRequired("uncertain recovery receipt missing")
    row=chain[-1]
    entry=row.get("execution",{}).get("recovery",{})
    if row["status"]!="RECOVERY_REQUIRED" or entry.get("status")!="RESTORED" or digest(row)!=expected_receipt_sha256:
        raise tx.RecoveryRequired("uncertain recovery completion handoff changed or attempted")
    verify_uncertain_recovery_archives(directory,row)
    source=original
    for prior in chain[:-1]:
        source=terminal_source(source,prior)
    if len(chain)>1:
        source={**source,"history_origin":original}
    e=Execution(root,source,row)
    if admit(e) is not True or read(root,source)!=row:
        raise tx.RecoveryRequired("uncertain recovery resource admission changed")
    entry={**entry,"original_phase":row["phase"],"status":"REVERSING"}
    e.save("ROLLING_BACK",recovery=entry)
    resources=reverse(e)
    if not isinstance(resources,dict) or set(resources)!={"configuration","units"}:
        raise tx.RecoveryRequired("uncertain recovery resource reversal not verified")
    verify_uncertain_recovery_archives(directory,e.row)
    entry={**entry,"status":"ACTIVATING"}
    e.save(recovery=entry,rollback_resources=resources)
    if activate(e) is not True or verify(e) is not True:
        raise tx.RecoveryRequired("uncertain recovery source activation not verified")
    verify_uncertain_recovery_archives(directory,e.row)
    proof={"source":row["source"],"revision":row["source_revision"],
           "resources_sha256":digest(resources),"restore_sha256":digest(entry["restore"]),"verified":True}
    e.save(status="ROLLED_BACK",rollback_verified=True,recovery={**entry,"status":"COMPLETE","completion":proof})
    return {"status":"RECOVERED","receipt_sha256":digest(e.row),"source":row["source"],"automatic_replay_allowed":False}


def reconcile_uncertain_recovery_completion(root,original,directory,*,expected_receipt_sha256,confirm,verify):
    """Confirm already-active restored source without replaying any effects."""
    if confirm!="RECOVER":
        raise ValueError("RECOVER confirmation required")
    chain=read_chain(root,original)
    if not chain:
        raise tx.RecoveryRequired("uncertain recovery receipt missing")
    row=chain[-1]
    entry=row.get("execution",{}).get("recovery",{})
    if row["status"]!="RECOVERY_REQUIRED" or entry.get("status")!="ACTIVATING" or digest(row)!=expected_receipt_sha256:
        raise tx.RecoveryRequired("uncertain recovery not eligible for activation reconciliation")
    verify_uncertain_recovery_archives(directory,row)
    source=original
    for prior in chain[:-1]:
        source=terminal_source(source,prior)
    if len(chain)>1:
        source={**source,"history_origin":original}
    e=Execution(root,source,row)
    if verify(e) is not True or read(root,source)!=row:
        raise tx.RecoveryRequired("uncertain recovery active source not independently verified")
    verify_uncertain_recovery_archives(directory,row)
    proof={"source":row["source"],"revision":row["source_revision"],
           "resources_sha256":digest(row["execution"]["rollback_resources"]),
           "restore_sha256":digest(entry["restore"]),"verified":True}
    e.save(status="ROLLED_BACK",rollback_verified=True,recovery={**entry,"status":"COMPLETE","completion":proof})
    return {"status":"RECOVERED","receipt_sha256":digest(e.row),"source":row["source"],"automatic_replay_allowed":False}


def prepared_view(row):
    """Return the exact immutable preparation embedded in a transition."""
    return {**{k:v for k,v in row.items() if k != "execution"},
            "status":"PREPARED","phase":"STAGED"}


class Execution:
    """Lifecycle-lock-owned execution receipt; not an effect authorization.

    Every effect is preceded by a durable intent. Unknown migration or
    activation effects are never automatically replayed. The concrete
    host adapter supplies real postconditions and rollback admission.
    """
    def __init__(self,root,record,row):
        self.root,self.record = root,record
        self.row = validate_binding(row,record)

    @classmethod
    def start(cls,root,record,row):
        if "mcp_request" in row or "mcp_compatibility" in row:
            raise tx.RecoveryRequired("MCP cross-release execution not qualified")
        if read(root,record) != row or row["status"] != "PREPARED":
            raise tx.RecoveryRequired("upgrade not prepared")
        started = {**row,"status":"RUNNING","phase":"QUIESCING",
                   "execution":{"schema_version":1,"migration_possible":False,
                                "activation_possible":False,"backup_receipt":None,"files":[]}}
        write(root,record,started)
        return cls(root,record,started)

    def save(self,phase=None,*,status=None,**evidence):
        if read(self.root,self.record) != self.row:
            raise tx.RecoveryRequired("upgrade execution receipt changed")
        row = {**self.row,"execution":{**self.row["execution"],**evidence}}
        if phase is not None:
            row["phase"] = phase
        if status is not None:
            row["status"] = status
        write(self.root,self.record,row)
        self.row = row

    def advance(self,phase,**evidence):
        current = self.row["phase"]
        if (self.row["status"] != "RUNNING" or phase == "ROLLING_BACK"
                or current == "ROLLING_BACK" or PHASES.index(phase) != PHASES.index(current)+1):
            raise tx.RecoveryRequired("unexpected upgrade phase transition")
        if phase == "BACKED_UP" and not evidence.get("backup_receipt"):
            raise tx.RecoveryRequired("verified pre-upgrade backup receipt required")
        if phase == "MIGRATING":
            evidence["migration_possible"] = True
        if phase == "ACTIVATING":
            evidence["activation_possible"] = True
        self.save(phase,**evidence)

    def record_file(self,row):
        if self.row["phase"] not in ("CONFIGURING","UPDATING_UNITS","ROLLING_BACK"):
            raise tx.RecoveryRequired("file effect outside transition phase")
        files = [dict(item) for item in self.row["execution"]["files"]]
        key = row["key"]
        if self.row["phase"] == "CONFIGURING":
            plan = self.row["configuration"]
            if (key != "configuration" or row["before"]["sha256"] != plan["before_sha256"]
                    or row["after_sha256"] != plan["after_sha256"]):
                raise tx.RecoveryRequired("configuration transition differs from plan")
        elif self.row["phase"] == "UPDATING_UNITS":
            planned = {"unit:"+item["kind"]+":"+item["name"]:item for item in self.row["units"]}
            if (key not in planned or row["before"]["sha256"] != planned[key]["before_sha256"]
                    or row["after_sha256"] != planned[key]["after_sha256"]):
                raise tx.RecoveryRequired("unit transition differs from plan")
        else:
            forward = next((item for item in files if "rollback:"+item["key"] == key),None)
            if (forward is None or row["before"]["identity"] != forward["after_identity"]
                    or row["before"]["sha256"] != forward["after_sha256"]
                    or row["after_sha256"] != forward["before"]["sha256"]
                    or row["parent_identity"] != forward["parent_identity"]):
                raise tx.RecoveryRequired("rollback file lineage differs")
        match = next((i for i,item in enumerate(files) if item["key"]==key),None)
        if match is None:
            if row.get("status") != "PUBLISHING":
                raise tx.RecoveryRequired("file publication intent missing")
            files.append(dict(row))
        else:
            previous = files[match]
            if (previous["before"] != row["before"] or previous["after_sha256"] != row["after_sha256"]
                    or previous["key"] != row["key"] or previous["parent_identity"] != row["parent_identity"]
                    or previous["after_identity"] != row["after_identity"]
                    or previous["status"] != "PUBLISHING" or row["status"] != "PUBLISHED"):
                raise tx.RecoveryRequired("file transition identity changed")
            files[match] = dict(row)
        self.save(files=files)

    def fail(self):
        self.save(status="RECOVERY_REQUIRED",
                  failed_phase=self.row["execution"].get("failed_phase",self.row["phase"]))


class RollbackExecution(Execution):
    """Internal ordered rollback transaction; concrete adapters own admission."""

    @classmethod
    def begin(cls,root,original,plan,*,expected_plan,confirm,writers_quiesced):
        if confirm!="ROLLBACK" or writers_quiesced is not True:
            raise ValueError("ROLLBACK confirmation and exclusive writers required")
        if plan!=expected_plan:
            raise tx.RecoveryRequired("rollback plan changed")
        chain=read_chain(root,original)
        if not chain or len(chain)>=MAX_HISTORY or plan.get("current_history_sha256")!=digest(chain[-1]):
            raise tx.RecoveryRequired("rollback plan is stale")
        source=original
        for prior in chain:
            source=terminal_source(source,prior)
        source={**source,"history_origin":original}
        row={"schema_version":1,"operation":"rollback","status":"RUNNING","phase":"QUIESCING",
            "source":plan["source"],"candidate":plan["target"],"mode":plan["mode"],
            "plan_sha256":plan["plan_sha256"],"previous_sha256":plan["current_history_sha256"],
            "candidate_identity":plan["target_identity"],"candidate_tree_sha256":plan["target_tree_sha256"],
            "candidate_payload_sha256":plan["target_payload_sha256"],"source_revision":plan["source_revision"],
            "candidate_head":plan["target_revision"],"configuration":plan["configuration"],
            "units":plan["units"],"package_actions":[],"rollback_plan":plan}
        row["preparation_sha256"]=digest({k:v for k,v in row.items() if k not in ("status","phase")})
        row["execution"]={"schema_version":1,"migration_possible":False,"restore_possible":False,
            "activation_possible":False,"backup_receipt":None,"files":[]}
        validate_binding(row,source)
        validate_rollback_lineage(chain,row)
        ref=archive_terminal(root,chain[-1])
        if ref!=row["previous_sha256"] or tx.read_json(root/RECEIPT)!=chain[-1]:
            raise tx.RecoveryRequired("rollback predecessor changed")
        write(root,source,row)
        return cls(root,source,row)

    def advance(self,phase,**evidence):
        current=self.row["phase"]
        if (self.row["status"]!="RUNNING" or phase=="COMPLETE"
                or ROLLBACK_PHASES.index(phase)!=ROLLBACK_PHASES.index(current)+1):
            raise tx.RecoveryRequired("unexpected rollback phase")
        if phase=="RESTORING":
            evidence["restore_possible"]=True
        if phase=="ACTIVATING":
            evidence["activation_possible"]=True
        self.save(phase,**evidence)

    def complete(self,proof):
        if self.row["phase"]!="COMMITTING":
            raise tx.RecoveryRequired("rollback commit phase differs")
        self.save("COMPLETE",status="COMMITTED",active=proof,active_sha256=digest(proof))


def run_rollback(root,original,plan,*,expected_plan,confirm,writers_quiesced,
                 quiesce,capture,configure,update_units,switch,restore,activate,verify,commit_verify=None):
    """Run ordered effects or stop at the durable external DBA handoff."""
    e=RollbackExecution.begin(root,original,plan,expected_plan=expected_plan,
                              confirm=confirm,writers_quiesced=writers_quiesced)
    try:
        if quiesce(e) is not True:
            raise tx.RecoveryRequired("rollback quiescence not confirmed")
        e.advance("BACKING_UP")
        safety=capture(e)
        if plan.get("external_dba_handoff"):
            handoff={"plan_sha256":plan["rollback_plan_sha256"],
                "database_identity":plan["database_identity"],"backup_receipt":safety,"status":"AWAITING_DBA"}
            e.advance("BACKED_UP",backup_receipt=safety,external_handoff=handoff)
            return {"status":"AWAITING_DBA","receipt_sha256":digest(e.row),
                    "handoff":handoff}
        e.advance("BACKED_UP",backup_receipt=safety)
    except Exception as exc:
        tx.report_failure("rollback."+e.row["phase"], exc)
        e.fail()
        return 6
    return continue_rollback(e,configure=configure,update_units=update_units,switch=switch,
        restore=restore,activate=activate,verify=verify,commit_verify=commit_verify)


def continue_rollback(e,*,configure,update_units,switch,restore,activate,verify,commit_verify=None,
                      external_empty_verified=None):
    """Continue only from the backup boundary; never resume uncertain effects."""
    if e.row["status"]!="RUNNING" or e.row["phase"]!="BACKED_UP":
        raise tx.RecoveryRequired("rollback continuation requires exact backup boundary")
    plan=e.row["rollback_plan"]
    if plan.get("external_dba_handoff"):
        expected={"handoff_sha256":digest(e.row["execution"]["external_handoff"]),
                  "database_identity":plan["database_identity"]}
        if external_empty_verified!=expected:
            raise tx.RecoveryRequired("external empty-target admission required")
    elif external_empty_verified is not None:
        raise tx.RecoveryRequired("unexpected external admission")
    def checked(fn):
        if fn(e) is not True:
            raise tx.RecoveryRequired("rollback phase not confirmed")
    try:
        e.advance("CONFIGURING",**({"external_empty_verified":external_empty_verified}
            if external_empty_verified is not None else {}))
        checked(configure)
        e.advance("CONFIGURED")
        e.advance("UPDATING_UNITS")
        checked(update_units)
        e.advance("UNITS_UPDATED")
        e.advance("SWITCHING")
        checked(switch)
        e.advance("SWITCHED")
        e.advance("RESTORING")
        e.advance("RESTORED",restored=restore(e))
        e.advance("ACTIVATING")
        checked(activate)
        e.advance("VERIFYING")
        proof=verify(e)
        e.advance("COMMITTING")
        if commit_verify is not None and commit_verify(e)!=proof:
            raise tx.RecoveryRequired("rollback commit proof changed")
        e.complete(proof)
        return 0
    except Exception as exc:
        tx.report_failure("rollback."+e.row["phase"], exc)
        e.fail()
        return 6


def reconcile_rollback(root,original,*,confirm,expected_plan_sha256,verify):
    """Only read-only postcondition reconciliation after durable restore."""
    if confirm!="ROLLBACK":
        raise ValueError("explicit ROLLBACK confirmation required")
    chain=read_chain(root,original)
    if not chain:
        raise tx.RecoveryRequired("rollback receipt missing")
    row=chain[-1]
    if (row["operation"]!="rollback"
            or row["rollback_plan"]["rollback_plan_sha256"]!=expected_plan_sha256
            or row["phase"] not in ("ACTIVATING","VERIFYING","COMMITTING","COMPLETE")):
        raise tx.RecoveryRequired("rollback needs explicit operator recovery")
    source=original
    for prior in chain[:-1]:
        source=terminal_source(source,prior)
    source={**source,"history_origin":original}
    e=RollbackExecution(root,source,row)
    proof=verify(e)
    if row["status"]=="COMMITTED":
        if proof!=row["execution"]["active"]:
            raise tx.RecoveryRequired("rollback reconciliation proof differs")
        return 0
    # Validate final evidence before changing the uncertain receipt.
    final={**row,"phase":"COMPLETE","status":"COMMITTED",
        "execution":{**row["execution"],"active":proof,"active_sha256":digest(proof)}}
    validate_binding(final,source)
    if read(root,source)!=row:
        raise tx.RecoveryRequired("rollback receipt changed")
    write(root,source,final)
    return 0


def file_identity(info):
    return {"device":info.st_dev,"inode":info.st_ino,"uid":info.st_uid,
            "gid":info.st_gid,"mode":stat.S_IMODE(info.st_mode)}


def read_owned_at(directory,name,expected,sha256,*,limit):
    """Read exact receipt-owned regular file through a pinned directory."""
    if Path(name).name != name or name in ("",".",".."):
        raise ValueError("invalid owned file name")
    fd = os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=directory)
    with os.fdopen(fd,"rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or file_identity(info) != expected):
            raise tx.RecoveryRequired("managed file identity changed")
        body = stream.read(limit+1)
    if len(body)>limit or hashlib.sha256(body).hexdigest()!=sha256:
        raise tx.RecoveryRequired("managed file content changed")
    current = os.stat(name,dir_fd=directory,follow_symlinks=False)
    if file_identity(current)!=expected or current.st_nlink!=1:
        raise tx.RecoveryRequired("managed file path changed")
    return body


def replace_owned_file(path,*,parent_identity,before,after,record,limit=262144):
    """Atomic replacement of an exact owned file, durable before effect.

    'before' binds inode/owner/mode and SHA256. Caller controls the root
    lifecycle lock and protected directory. Record the staged inode
    before rename so a crash can distinguish old/new/foreign. No
    permission changes to the existing file, no arbitrary path override.
    """
    path = Path(path)
    parent = tx.protected_dir(path.parent)
    directory = os.open(parent,os.O_DIRECTORY|os.O_NOFOLLOW)
    temp = None
    try:
        if file_identity(os.fstat(directory)) != parent_identity:
            raise tx.RecoveryRequired("managed file directory changed")
        original = read_owned_at(directory,path.name,before["identity"],before["sha256"],limit=limit)
        if len(after)>limit or not after:
            raise ValueError("invalid replacement bytes")
        if after == original:
            raise ValueError("unchanged file does not require replacement")
        after_hash = hashlib.sha256(after).hexdigest()
        fd,temporary = tempfile.mkstemp(prefix=".datarelay-transition-",dir=f"/proc/self/fd/{directory}")
        temp = Path(temporary).name
        with os.fdopen(fd,"wb") as stream:
            desired = before["identity"]
            if desired["uid"] != os.geteuid():
                raise tx.RecoveryRequired("managed file must be operator-owned")
            if os.fstat(stream.fileno()).st_gid != desired["gid"]:
                os.fchown(stream.fileno(),desired["uid"],desired["gid"])
            os.fchmod(stream.fileno(),desired["mode"])
            stream.write(after)
            stream.flush()
            os.fsync(stream.fileno())
            staged = file_identity(os.fstat(stream.fileno()))
        evidence = {"before":before,"after_sha256":after_hash,"parent_identity":parent_identity,
                    "after_identity":staged,"status":"PUBLISHING"}
        record(evidence)
        # Revalidate after recording intent. A non-cooperating privileged
        # operator must not edit these protected paths concurrently; the
        # lifecycle lock serializes supported operations, not arbitrary root.
        read_owned_at(directory,path.name,before["identity"],before["sha256"],limit=limit)
        if file_identity(parent.lstat())!=parent_identity:
            raise tx.RecoveryRequired("managed file directory replaced")
        os.replace(temp,path.name,src_dir_fd=directory,dst_dir_fd=directory)
        temp = None
        os.fsync(directory)
        if read_owned_at(directory,path.name,staged,after_hash,limit=limit)!=after:
            raise tx.RecoveryRequired("managed file replacement not confirmed")
        if file_identity(parent.lstat())!=parent_identity:
            raise tx.RecoveryRequired("managed file directory replaced")
        result = {**evidence,"status":"PUBLISHED"}
        record(result)
        return result
    finally:
        if temp is not None:
            try:
                os.unlink(temp,dir_fd=directory)
            except FileNotFoundError:
                pass
        os.close(directory)


def inspect_file_transition(path,row,*,parent_identity,limit=262144):
    """Classify durable intent as OLD, NEW, or unknown (never overwrite)."""
    path = Path(path)
    if row.get("parent_identity") != parent_identity:
        raise tx.RecoveryRequired("managed file parent evidence differs")
    parent = tx.protected_dir(path.parent)
    directory = os.open(parent,os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        if file_identity(os.fstat(directory))!=parent_identity:
            raise tx.RecoveryRequired("managed file parent changed")
        for label,identity,sha in (
            ("OLD",row["before"]["identity"],row["before"]["sha256"]),
            ("NEW",row["after_identity"],row["after_sha256"])):
            try:
                read_owned_at(directory,path.name,identity,sha,limit=limit)
            except (OSError,tx.RecoveryRequired):
                continue
            if file_identity(parent.lstat())!=parent_identity:
                raise tx.RecoveryRequired("managed file parent changed")
            return label
        raise tx.RecoveryRequired("unknown managed file transition outcome")
    finally:
        os.close(directory)


def revert_owned_file(path,row,original,*,record,limit=262144):
    """Reverse only exact transition-owned bytes using verified archive data.

    A rollback publishes a new inode and records separate durable intent;
    the original receipt is never rewritten. If no forward effect occurred,
    leave the original inode untouched.
    """
    if hashlib.sha256(original).hexdigest() != row["before"]["sha256"]:
        raise tx.RecoveryRequired("rollback file bytes differ")
    parent = row["parent_identity"]
    observed = inspect_file_transition(path,row,parent_identity=parent,limit=limit)
    if observed == "OLD":
        return row["before"]
    result = replace_owned_file(path,parent_identity=parent,
        before={"identity":row["after_identity"],"sha256":row["after_sha256"]},
        after=original,record=record,limit=limit)
    return {"identity":result["after_identity"],"sha256":result["after_sha256"]}


def upgrade_reconciliation_eligible(row):
    """Only durable migration completion and possible activation qualify."""
    effects=row.get("execution",{})
    return (isinstance(effects,dict) and row.get("operation")=="upgrade"
            and row.get("status") in ("RUNNING","RECOVERY_REQUIRED","COMMITTED")
            and row.get("phase") in ("ACTIVATING","VERIFYING","COMMITTING","COMPLETE")
            and effects.get("migration_possible") is True
            and effects.get("activation_possible") is True
            and not effects.get("rollback_verified")
            and not effects.get("rollback_resources")
            and not effects.get("recovery")
            and effects.get("failed_phase",row["phase"]) in ("ACTIVATING","VERIFYING","COMMITTING","COMPLETE")
            and isinstance(effects.get("backup_receipt"),dict))


def reconcile_transition(root,original,*,confirm,expected_receipt_sha256,verify):
    """Confirm already-observed effects only; never rerun an upgrade callback."""
    if confirm!="UPGRADE":
        raise ValueError("explicit UPGRADE confirmation required")
    chain=read_chain(root,original)
    if not chain:
        raise tx.RecoveryRequired("upgrade receipt missing")
    row=chain[-1]
    if not upgrade_reconciliation_eligible(row):
        raise tx.RecoveryRequired("upgrade effects require explicit recovery")
    previous=digest(row)
    reconciliation=row["execution"].get("reconciliation")
    if expected_receipt_sha256!=previous and not (
            row["status"]=="COMMITTED" and isinstance(reconciliation,dict)
            and reconciliation.get("receipt_sha256")==expected_receipt_sha256
            and not maintenance_records(row)):
        raise tx.RecoveryRequired("upgrade reconciliation receipt changed")
    maintenance_records(row)
    source=original
    for prior in chain[:-1]:
        source=terminal_source(source,prior)
    if len(chain)>1:
        source={**source,"history_origin":original}
    e=Execution(root,source,row)
    proof=verify(e)
    if read(root,source)!=row:
        raise tx.RecoveryRequired("upgrade receipt changed during reconciliation")
    if row["status"]=="COMMITTED":
        if proof!=row["execution"]["active"]:
            raise tx.RecoveryRequired("upgrade reconciliation proof differs")
        return 0
    e.save("COMPLETE",status="COMMITTED",active=proof,active_sha256=digest(proof),
           reconciliation={"receipt_sha256":previous,"phase":row["phase"],"status":row["status"]})
    return 0


def run_transition(root,record,prepared,*,quiesce,capture,configure,update_units,
                   switch,migrate,activate,verify,commit,rollback,apply_package_changes=None):
    """Run an already-admitted transition using concrete effect adapters.

    All callbacks must return confirmed evidence/True, not success based
    solely on command exit. The caller holds the lifecycle lock and has
    admitted the authenticated candidate and the operator's effect scope.
    Rollback is independently verified, never inferred from a failure.
    """
    if "mcp_compatibility" in prepared:
        raise tx.RecoveryRequired("MCP cross-release execution and grant-preserving rollback not qualified")
    if prepared["package_actions"] and apply_package_changes is None:
        raise tx.RecoveryRequired("explicit package transition adapter required")
    execution = Execution.start(root,record,prepared)
    def checked(fn,*args):
        if fn(*args) is not True:
            raise tx.RecoveryRequired("upgrade phase not confirmed")
    try:
        checked(quiesce,execution)
        execution.advance("BACKING_UP")
        receipt = capture(execution)
        if (not isinstance(receipt,dict) or not isinstance(receipt.get("name"),str)
                or not re.fullmatch(r"upgrade-[0-9]+\.[0-9]+\.[0-9]+-to-[0-9]+\.[0-9]+\.[0-9]+-[0-9]{8}T[0-9]{6}Z\.json",receipt["name"])
                or not isinstance(receipt.get("sha256"),str) or not tx.DIGEST.fullmatch(receipt["sha256"])):
            raise tx.RecoveryRequired("pre-upgrade backup not confirmed")
        execution.advance("BACKED_UP",backup_receipt=receipt)
        if prepared["package_actions"]:
            entry={"status":"APPLYING","preparation_sha256":prepared["preparation_sha256"],
                   "actions_sha256":digest(prepared["package_actions"]),"proof":None}
            execution.save(package_transition=entry)
            checked(apply_package_changes,execution)
            proof=package_application_proof(root,execution.row)
            if packages.package_state()!=proof["after"]:
                raise tx.RecoveryRequired("upgrade package state not confirmed")
            execution.save(package_transition={**entry,"status":"APPLIED","proof":proof})
        execution.advance("CONFIGURING")
        checked(configure,execution)
        execution.advance("CONFIGURED")
        execution.advance("UPDATING_UNITS")
        checked(update_units,execution)
        execution.advance("UNITS_UPDATED")
        execution.advance("SWITCHING")
        checked(switch,execution)
        execution.advance("SWITCHED")
        execution.advance("MIGRATING")
        checked(migrate,execution)
        execution.advance("MIGRATED")
        execution.advance("ACTIVATING")
        checked(activate,execution)
        execution.advance("VERIFYING")
        checked(verify,execution)
        execution.advance("COMMITTING")
        active = commit(execution)
        if not isinstance(active,dict):
            raise tx.RecoveryRequired("active release commit evidence missing")
        execution.save("COMPLETE",status="COMMITTED",active=active,active_sha256=digest(active))
        return 0
    except Exception as exc:
        tx.report_failure("upgrade."+execution.row["phase"], exc)
        # No automatic rollback once candidate runtime may have accepted
        # writes or commit might have changed active authority. The
        # concrete rollback adapter must also decline unknown DB effects.
        if (execution.row["execution"].get("migration_possible")
                or execution.row["execution"].get("activation_possible")
                or execution.row["execution"].get("package_transition")):
            execution.fail()
            return 6
        try:
            execution.save("ROLLING_BACK",failed_phase=execution.row["phase"])
            checked(rollback,execution)
            execution.save(status="ROLLED_BACK",rollback_verified=True)
            return 5
        except Exception as exc:
            tx.report_failure("upgrade-compensation."+execution.row["phase"], exc)
            execution.fail()
            return 6
