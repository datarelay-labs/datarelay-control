"""Strict, non-activating release preparation for MCP-capable hosts.

The first supported cross-release contract is intentionally schema/revision
preserving, with the MCP listener disabled. A database restore is not a
rollback primitive for grants or revocation tombstones. Only candidate
preparation and read-only revalidation are exposed here.
"""
from copy import deepcopy

import install_mcp_resources as resources
import install_mcp_transition as profile
import install_transaction as tx
import install_upgrade as upgrade

STABLE = ("issuer", "catalog", "role", "database_oid", "server_version",
          "revision", "schema_version", "configuration_sha256",
          "product_configuration_sha256")
SCHEMA = "packaging/native/mcp/schema-v1.sql"


def source_snapshot(adapter):
    """Caller holds the lifecycle lock. Require an owned, disabled MCP API."""
    context = adapter._context()
    observed = adapter.observe()
    if (observed["resource_profile"], observed["loaded_profile"], observed["api_active"],
            observed["health"]) != ("base", "base", True, True):
        raise tx.RecoveryRequired("disable MCP before release preparation")
    if observed["history"] != context["history"] or observed["admission_sha256"] != resources.binding(context["admission"]):
        raise tx.RecoveryRequired("source admission changed")
    rows = profile.read_chain(adapter.root)
    # Validate the same canonical lineage as the next profile plan, including
    # a terminal release bridge with no profile effects in the new epoch.
    next_plan = adapter._plan_locked(source="base", target="mcp")
    if (next_plan["history"] != context["history"]
            or next_plan["admission"] != context["admission"]
            or next_plan["source_resources_sha256"] != observed["resources_sha256"]):
        raise tx.RecoveryRequired("source MCP history is not settled")
    options = context["options"]
    owner = adapter._ownership(context)
    config = resources.inspect(adapter.directory, adapter.root, owner,
        directory_identity=options["directory_identity"], service_gid=options["service_gid"])
    snapshot = {"history": context["history"], "admission": context["admission"],
            "resources_sha256": observed["resources_sha256"],
            "configuration_receipt_sha256": upgrade.digest(config),
            "profile_history_sha256": upgrade.digest(rows), "scheduler": observed["scheduler"]}
    if "ownership_admission" in context:
        snapshot["ownership_admission"] = owner
    return snapshot


def request(source, candidate, *, candidate_payload_sha256):
    target = upgrade.release_identity(candidate["version"], candidate["artifact_sha256"])
    if (not upgrade.version_order(source["history"]["version"], target["version"])
            or not tx.DIGEST.fullmatch(candidate_payload_sha256)
            or candidate.get("runtime_profile") != "mcp"
            or not tx.DIGEST.fullmatch(candidate.get("runtime_profile_lock_sha256", ""))):
        raise ValueError("strict newer MCP-capable release required")
    return {"source": deepcopy(source), "candidate": target,
            "candidate_payload_sha256": candidate_payload_sha256,
            "candidate_runtime_lock_sha256": candidate["runtime_profile_lock_sha256"],
            "initial_api_profile": "base", "activation_authorized": False}


def compatibility(plan, candidate_admission, preparation, inputs, *, source_schema, candidate_schema):
    snapshot = plan["source"]
    source = snapshot["admission"]
    history = snapshot["history"]
    resources.binding(source)
    resources.binding(candidate_admission)
    owner = snapshot.get("ownership_admission", source)
    resources.binding(owner)
    required = {"history", "admission", "resources_sha256",
                "configuration_receipt_sha256", "profile_history_sha256", "scheduler"}
    if (set(snapshot) not in (required, required | {"ownership_admission"})
            or any(owner[k] != source[k] for k in STABLE)
            or any(not isinstance(snapshot.get(k), str) or not tx.DIGEST.fullmatch(snapshot[k])
                   for k in ("resources_sha256", "configuration_receipt_sha256", "profile_history_sha256"))
            or not profile.scheduler_identity(snapshot["scheduler"])
            or any(history[k] != source[k] for k in ("artifact_sha256", "revision", "release_tree_sha256"))
            or not upgrade.version_order(history["version"], plan["candidate"]["version"])):
        raise tx.RecoveryRequired("MCP release source binding differs")
    if (any(source[k] != candidate_admission[k] for k in STABLE)
            or candidate_admission["artifact_sha256"] != plan["candidate"]["artifact_sha256"]
            or candidate_admission["runtime_profile_lock_sha256"] != plan["candidate_runtime_lock_sha256"]
            or candidate_admission["payload_inventory_sha256"] != plan["candidate_payload_sha256"]
            or inputs["payload_sha256"] != plan["candidate_payload_sha256"]
            or inputs["tree_sha256"] != candidate_admission["release_tree_sha256"]
            or inputs["revision"] != inputs["head"] or inputs["head"] != source["revision"]
            or source_schema != candidate_schema or not tx.DIGEST.fullmatch(source_schema)
            or inputs["configuration"]["before_sha256"] != inputs["configuration"]["after_sha256"]
            or inputs["configuration"]["added_keys"] or inputs["units"] or inputs["package_actions"]):
        raise tx.RecoveryRequired("MCP release requires unchanged schema, catalog, revision, config, units and packages")
    return {"schema_version": 1, "request": deepcopy(plan), "request_sha256": upgrade.digest(plan),
            "candidate_admission": deepcopy(candidate_admission),
            "candidate_preparation": deepcopy(preparation),
            "schema_sql_sha256": source_schema,
            "database_restore_allowed": False, "activation_authorized": False}


def validate_intent(row):
    """The explicit MCP request is bound before preparation starts."""
    plan = row["mcp_request"]
    if (not isinstance(plan, dict) or set(plan) != {"source", "candidate",
            "candidate_payload_sha256", "candidate_runtime_lock_sha256",
            "initial_api_profile", "activation_authorized"}
            or plan["candidate"] != row["candidate"]
            or plan["initial_api_profile"] != "base" or plan["activation_authorized"] is not False
            or row["operation"] != "upgrade"
            or row["source"] != {k:plan["source"]["history"][k] for k in ("version","artifact_sha256")}
            or row["mode"] != plan["source"]["history"]["mode"]
            or row["plan_sha256"] != plan["source"]["history"]["original_plan_sha256"]
            or not all(isinstance(plan[k], str) and tx.DIGEST.fullmatch(plan[k])
                       for k in ("candidate_payload_sha256","candidate_runtime_lock_sha256"))):
        raise tx.RecoveryRequired("MCP preparation intent differs")
    resources.binding(plan["source"]["admission"])
    if not upgrade.version_order(row["source"]["version"], row["candidate"]["version"]):
        raise tx.RecoveryRequired("MCP preparation version order differs")
    if "mcp_compatibility" not in row:
        if (row["phase"] != "STAGING" or row["status"] not in ("PREPARING","RECOVERY_REQUIRED")
                or "execution" in row or "preparation_sha256" in row):
            raise tx.RecoveryRequired("MCP stage requires explicit compatibility")
    elif row["mcp_compatibility"].get("request") != plan:
        raise tx.RecoveryRequired("MCP staged request changed")
    return plan


def validate_staged(row):
    """Validate immutable compatibility extension without opening legacy effects."""
    plan = validate_intent(row)
    proof = row["mcp_compatibility"]
    if (not isinstance(proof, dict) or set(proof) != {"schema_version", "request", "request_sha256",
            "candidate_admission", "candidate_preparation", "schema_sql_sha256",
            "database_restore_allowed", "activation_authorized"}
            or type(proof["schema_version"]) is not int or proof["schema_version"] != 1
            or proof["request_sha256"] != upgrade.digest(proof["request"])
            or proof["database_restore_allowed"] is not False or proof["activation_authorized"] is not False
            or row["operation"] != "upgrade"
            or ("execution" not in row and (row["status"] != "PREPARED" or row["phase"] != "STAGED"))):
        raise tx.RecoveryRequired("MCP staged compatibility receipt differs")
    plan = proof["request"]
    if (set(plan) != {"source", "candidate", "candidate_payload_sha256", "candidate_runtime_lock_sha256",
                      "initial_api_profile", "activation_authorized"}
            or plan["candidate"] != row["candidate"] or plan["initial_api_profile"] != "base"
            or plan["activation_authorized"] is not False
            or plan["source"]["history"]["original_plan_sha256"] != row["plan_sha256"]
            or plan["source"]["history"]["mode"] != row["mode"]
            or {k:plan["source"]["history"][k] for k in ("version", "artifact_sha256")} != row["source"]):
        raise tx.RecoveryRequired("MCP staged release request differs")
    preparation = proof["candidate_preparation"]
    if (preparation.get("status") != "PREPARED" or preparation.get("phase") != "complete"
            or preparation.get("installation_authorized") is not False
            or preparation.get("canonical", {}).get("installation_authorized") is not False
            or any(preparation.get("canonical", {}).get(k) is not True for k in
                   ("signature_verified", "artifact_integrity_verified", "publisher_trust_pin_verified"))
            or preparation.get("runtime_profile") != "mcp"
            or preparation.get("runtime_profile_lock_sha256") != plan["candidate_runtime_lock_sha256"]
            or any(preparation.get("canonical", {}).get(k) != preparation.get(k)
                   for k in ("version", "artifact_sha256", "manifest_sha256"))
            or not isinstance(preparation.get("manifest_sha256"), str)
            or not tx.DIGEST.fullmatch(preparation["manifest_sha256"])
            or preparation.get("artifact_sha256") != row["candidate"]["artifact_sha256"]
            or preparation.get("version") != row["candidate"]["version"]
            or preparation.get("release_tree_sha256") != row["candidate_tree_sha256"]
            or preparation.get("payload_inventory_sha256") != row.get("candidate_payload_sha256")):
        raise tx.RecoveryRequired("MCP staged preparation differs")
    inputs = dict(payload_sha256=row.get("candidate_payload_sha256"), tree_sha256=row["candidate_tree_sha256"],
        revision=row["source_revision"], head=row["candidate_head"], configuration=row["configuration"],
        units=row["units"], package_actions=row["package_actions"])
    if compatibility(plan, proof["candidate_admission"], preparation, inputs,
            source_schema=proof["schema_sql_sha256"], candidate_schema=proof["schema_sql_sha256"]) != proof:
        raise tx.RecoveryRequired("MCP compatibility projection differs")
    return proof


def stage(root, original, doc, plan, *, expected_plan_sha256, confirm, observe_source, prepare_candidate):
    """Use the existing first upgrade intent and immutable prepared receipt.

    Call under the host lock. No activate/rollback/restore callbacks exist.
    The candidate preparation callback must independently verify signed
    artifacts, seal, DB/catalog and candidate parser/compatibility.
    """
    plan = deepcopy(plan)
    if confirm != "PREPARE_MCP_RELEASE" or expected_plan_sha256 != upgrade.digest(plan):
        raise ValueError("explicit MCP release preparation confirmation required")
    if (upgrade.release_identity(doc["version"], doc["artifact_sha256"]) != plan["candidate"]
            or doc.get("runtime_profile") != "mcp"
            or doc.get("runtime_profile_lock_sha256") != plan["candidate_runtime_lock_sha256"]
            or any(original[k] != plan["source"]["history"][k] for k in ("version", "artifact_sha256", "mode"))
            or original["plan_sha256"] != plan["source"]["history"]["original_plan_sha256"]):
        raise tx.RecoveryRequired("MCP release request identity differs")
    if observe_source(None) != plan["source"]:
        raise tx.RecoveryRequired("MCP source changed before staging")
    row = upgrade.begin(root, original, doc, mcp_request=plan)
    try:
        inputs, proof = prepare_candidate()
        if observe_source(row) != plan["source"]:
            raise tx.RecoveryRequired("MCP source changed during staging")
        result = upgrade.candidate_evidence(original, {**row, "mcp_compatibility": proof}, **inputs)
        validate_staged(result)
        upgrade.write(root, original, result)
        return result
    except Exception:
        upgrade.write(root, original, {**row, "status":"RECOVERY_REQUIRED", "phase":"STAGING"})
        raise
