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

import install_transaction as tx
import install_database as database
import install_backup as backup
import install_service as services

RECEIPT = ".install-upgrade.json"
PHASES = ("STAGING", "STAGED", "QUIESCING", "BACKING_UP", "BACKED_UP",
          "SWITCHING", "SWITCHED", "MIGRATING", "MIGRATED",
          "ACTIVATING", "VERIFYING", "COMMITTING", "COMPLETE")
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


def validate_binding(receipt, record):
    if (not isinstance(receipt,dict) or receipt.get("schema_version") != 1
            or receipt.get("operation") != "upgrade"
            or receipt.get("status") not in STATUSES or receipt.get("phase") not in PHASES
            or receipt.get("source") != release_identity(record["version"],record["artifact_sha256"])
            or receipt.get("mode") != record["mode"] or receipt.get("plan_sha256") != record["plan_sha256"]):
        raise tx.RecoveryRequired("upgrade receipt identity differs")
    tx.validate_identity(record["version"],record["artifact_sha256"],record["mode"],record["plan_sha256"])
    candidate = receipt.get("candidate",{})
    if (candidate != release_identity(candidate.get("version"),candidate.get("artifact_sha256"))
            or not version_order(record["version"],candidate["version"])):
        raise tx.RecoveryRequired("upgrade candidate identity differs")
    if receipt["status"] == "PREPARED":
        if receipt["phase"] != "STAGED":
            raise tx.RecoveryRequired("upgrade stage not confirmed")
        stable = {k:v for k,v in receipt.items() if k not in ("status","phase","preparation_sha256")}
        if receipt.get("preparation_sha256") != digest(stable):
            raise tx.RecoveryRequired("upgrade preparation digest differs")
    if receipt["status"] == "COMMITTED" and receipt["phase"] != "COMPLETE":
        raise tx.RecoveryRequired("upgrade commit not confirmed")
    return receipt


def read(root, record):
    return validate_binding(tx.read_json(tx.protected_dir(root)/RECEIPT), record)


def write(root, record, receipt):
    validate_binding(receipt,record)
    if len((json.dumps(receipt,sort_keys=True,indent=2)+"\n").encode())>65536:
        raise tx.RecoveryRequired("upgrade receipt too large")
    tx.atomic_json(tx.protected_dir(root)/RECEIPT,receipt)


def begin(root, record, doc):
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
    write(root,record,row)
    return row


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


def unit_transition(source_release,candidate_release,*,dedicated):
    old = services.expected_files(source_release,dedicated=dedicated)
    new = services.expected_files(candidate_release,dedicated=dedicated)
    if set(old) != set(new):
        raise tx.RecoveryRequired("candidate unit inventory changed")
    return [{"kind":kind,"name":name,
             "before_sha256":hashlib.sha256(old[kind,name]).hexdigest(),
             "after_sha256":hashlib.sha256(new[kind,name]).hexdigest()}
            for kind,name in old if old[kind,name] != new[kind,name]]


def candidate_evidence(record, receipt, *, identity, tree_sha256, revision, head,
                       configuration, units, package_actions):
    if not tx.DIGEST.fullmatch(tree_sha256):
        raise ValueError("candidate tree digest invalid")
    if not all(re.fullmatch(r"[A-Za-z0-9_]{1,64}",v) for v in (revision,head)):
        raise ValueError("candidate migration revision invalid")
    result = {**receipt,"status":"PREPARED","phase":"STAGED",
              "candidate_identity":identity,"candidate_tree_sha256":tree_sha256,
              "source_revision":revision,"candidate_head":head,
              "configuration":configuration,"units":units,"package_actions":package_actions}
    # Bind all immutable readiness facts; the transition cannot silently
    # substitute a different staged tree, configuration plan or DB head.
    result["preparation_sha256"] = digest({k:v for k,v in result.items()
                                           if k not in ("status","phase")})
    return validate_binding(result,record)


def verify_prepared(root, record, *, candidate, identity, tree_sha256,
                    configuration, units, package_actions, revision, head):
    row = read(root,record)
    if row["status"] != "PREPARED":
        raise tx.RecoveryRequired("upgrade not prepared")
    if (row["candidate"] != candidate or row["candidate_identity"] != identity
            or row["candidate_tree_sha256"] != tree_sha256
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
    if prepared.get("status") != "PREPARED" or prepared.get("phase") != "STAGED":
        raise tx.RecoveryRequired("upgrade preparation not confirmed")
    source = prepared["source"]
    validate_binding(prepared,{**source,"mode":prepared["mode"],"plan_sha256":prepared["plan_sha256"]})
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
