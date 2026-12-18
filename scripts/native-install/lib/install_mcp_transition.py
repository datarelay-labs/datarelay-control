"""Durable API-only profile transition contract.

Internal orchestration only. A concrete host adapter must supply fresh
authenticated history, resource admission and independent observations.
The public operator dispatcher remains closed to optional activation.
No schema migration, database restore, pointer switch or scheduler action
belongs to this state machine.
"""
from copy import deepcopy
import re

import install_mcp_resources as resources
import install_transaction as tx
import install_upgrade as upgrade

RECEIPT = ".install-mcp-transition.json"
PHASES = ("STOP_API", "CHANGE_RESOURCES", "RELOAD_UNITS", "START_API", "VERIFY")
PROFILES = ("base", "mcp")
MAX_HISTORY = 64


def history_binding(original, chain, *, current, release_tree_sha256, revision):
    """Project a validated existing install/upgrade history, not a new pointer."""
    tx.validate_identity(original["version"], original["artifact_sha256"],
                         original["mode"], original["plan_sha256"])
    active = {key: original[key] for key in ("version", "artifact_sha256")}
    head = original.get("revision")
    for row in chain:
        if row.get("source") != active:
            raise tx.RecoveryRequired("profile transition history source differs")
        upgrade.maintenance_records(row)
        if row["status"] == "COMMITTED":
            active = row["candidate"]
            head = row["candidate_head"]
        elif upgrade.verified_upgrade_reversal(row):
            head = row["source_revision"]
        else:
            raise tx.RecoveryRequired("profile transition requires terminal history")
    if (current != "releases/" + active["version"]
            or not isinstance(release_tree_sha256, str) or not tx.DIGEST.fullmatch(release_tree_sha256)
            or not isinstance(revision, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", revision)
            or (head is not None and head != revision)):
        raise tx.RecoveryRequired("profile transition effective release differs")
    return {**active, "original_sha256": upgrade.digest(original),
            "history_sha256": upgrade.digest(chain), "mode": original["mode"],
            "original_plan_sha256": original["plan_sha256"],
            "release_tree_sha256": release_tree_sha256, "revision": revision}


def validate_plan(plan):
    keys = {"source", "target", "history", "admission", "admission_sha256",
            "source_resources_sha256", "target_resources_sha256"}
    if (not isinstance(plan, dict) or set(plan) not in (keys, keys | {"release_bridge_sha256"})
            or ("release_bridge_sha256" in plan and
                (not isinstance(plan["release_bridge_sha256"], str)
                 or not tx.DIGEST.fullmatch(plan["release_bridge_sha256"])))):
        raise ValueError("invalid profile transition plan")
    source, target = plan["source"], plan["target"]
    if source not in PROFILES or target not in PROFILES or source == target:
        raise ValueError("explicit opposite profiles required")
    history, evidence = plan["history"], plan["admission"]
    if not isinstance(history, dict) or set(history) != {"version", "artifact_sha256",
            "original_sha256", "history_sha256", "mode", "original_plan_sha256",
            "release_tree_sha256", "revision"}:
        raise ValueError("invalid committed profile history")
    tx.validate_identity(history["version"], history["artifact_sha256"], history["mode"],
                         history["original_plan_sha256"])
    if (any(not isinstance(v, str) or not tx.DIGEST.fullmatch(v) for v in
            (history["original_sha256"], history["history_sha256"], history["release_tree_sha256"],
             plan["source_resources_sha256"], plan["target_resources_sha256"]))
            or resources.binding(evidence) != plan["admission_sha256"]
            or any(evidence[key] != history[key] for key in
                   ("artifact_sha256", "release_tree_sha256", "revision"))
            or plan["source_resources_sha256"] == plan["target_resources_sha256"]):
        raise ValueError("profile transition admission differs")


def scheduler_identity(value):
    return (isinstance(value, dict)
            and set(value) == {"MainPID", "InvocationID", "ExecMainStartTimestampMonotonic"}
            and all(isinstance(v, str) for v in value.values())
            and re.fullmatch(r"[1-9][0-9]*", value["MainPID"])
            and re.fullmatch(r"[1-9][0-9]*", value["ExecMainStartTimestampMonotonic"])
            and re.fullmatch(r"[0-9a-f]{32}", value["InvocationID"])
            and value["InvocationID"] != "0"*32)


def validate_observation(row, plan, phase, baseline=None):
    """Only exact resource, loaded profile, catalog and runtime evidence."""
    source, target = plan["source"], plan["target"]
    expected = {
        "BEFORE": (source, source, True),
        "STOP_API": (source, source, False),
        "CHANGE_RESOURCES": (target, source, False),
        "RELOAD_UNITS": (target, target, False),
        "START_API": (target, target, True),
        "VERIFY": (target, target, True),
    }[phase]
    if (not isinstance(row, dict) or set(row) != {"resource_profile", "loaded_profile",
            "api_active", "scheduler", "history", "admission_sha256", "resources_sha256", "health"}
            or (row["resource_profile"], row["loaded_profile"], row["api_active"]) != expected
            or type(row["api_active"]) is not bool
            or row["history"] != plan["history"] or row["admission_sha256"] != plan["admission_sha256"]
            or row["resources_sha256"] != plan[("source" if expected[0] == source else "target") + "_resources_sha256"]
            or not scheduler_identity(row["scheduler"])
            or baseline is not None and row["scheduler"] != baseline
            or row["health"] is not expected[2]):
        raise tx.RecoveryRequired("profile transition postcondition differs")
    return row


def validate_receipt(row, plan):
    validate_plan(plan)
    if (not isinstance(row, dict) or set(row) != {"schema_version", "plan", "plan_sha256",
            "status", "phase", "completed", "scheduler", "previous_sha256"}
            or type(row["schema_version"]) is not int or row["schema_version"] != 1
            or row["plan"] != plan or row["plan_sha256"] != upgrade.digest(plan)
            or (row["previous_sha256"] is not None and
                (not isinstance(row["previous_sha256"], str) or not tx.DIGEST.fullmatch(row["previous_sha256"])))
            or not scheduler_identity(row["scheduler"])
            or row["status"] not in ("RUNNING", "RECOVERY_REQUIRED", "COMMITTED", "ROLLED_BACK")
            or not isinstance(row["completed"], list)
            or row["completed"] != list(PHASES[:len(row["completed"])])):
        raise tx.RecoveryRequired("profile transition receipt differs")
    if row["status"] == "COMMITTED":
        valid = row["phase"] == "COMPLETE" and row["completed"] == list(PHASES)
    elif row["status"] == "ROLLED_BACK":
        valid = row["phase"] == "RESTORED"
    else:
        n = len(row["completed"])
        valid = n < len(PHASES) and row["phase"] == PHASES[n]
    if not valid:
        raise tx.RecoveryRequired("profile transition phase differs")
    return row


def archive_path(root, digest):
    if not isinstance(digest, str) or not tx.DIGEST.fullmatch(digest):
        raise tx.RecoveryRequired("invalid profile history digest")
    return root / (".install-mcp-transition-" + digest + ".json")


def terminal_profile(row):
    if row["status"] == "COMMITTED":
        return row["plan"]["target"], row["plan"]["target_resources_sha256"]
    if row["status"] == "ROLLED_BACK":
        return row["plan"]["source"], row["plan"]["source_resources_sha256"]
    raise tx.RecoveryRequired("profile predecessor is not terminal")


def verify_successor(prior, plan, *, bridge=False):
    selected, digest = terminal_profile(prior)
    if (plan["source"] != selected or plan["source_resources_sha256"] != digest
            or not bridge and (plan["history"] != prior["plan"]["history"]
                or plan["admission_sha256"] != prior["plan"]["admission_sha256"]
                or plan.get("release_bridge_sha256") != prior["plan"].get("release_bridge_sha256"))):
        raise tx.RecoveryRequired("profile history lineage differs")


def verify_release_bridge(root, prefix, plan):
    """Cross an authenticated release event without rewriting profile history.

    The bridge refers to the canonical upgrade receipt, never a caller
    supplied admission. The entire previous profile prefix must match
    the exact disabled source observed by that event.
    """
    from install_mcp_switch import terminal_binding
    original = tx.read_json(root / ".install-transaction.json")
    chain = upgrade.read_chain(root, original)
    matches = [(i, row) for i, row in enumerate(chain)
               if upgrade.digest(row) == plan.get("release_bridge_sha256")]
    if len(matches) != 1:
        raise tx.RecoveryRequired("profile release bridge missing")
    index, event = matches[0]
    terminal = terminal_binding(event)
    snapshot = event["mcp_request"]["source"]
    history = snapshot["history"]
    expected = {**history, **terminal["active"], "history_sha256": upgrade.digest(chain[:index+1]),
                "release_tree_sha256": terminal["effective_admission"]["release_tree_sha256"],
                "revision": terminal["revision"]}
    if (plan["source"] != "base" or plan["history"] != expected
            or plan["admission"] != terminal["effective_admission"]
            or plan["source_resources_sha256"] != snapshot["resources_sha256"]
            or upgrade.digest(prefix) != terminal["profile_history_sha256"]):
        raise tx.RecoveryRequired("profile release bridge lineage differs")
    if prefix:
        prior = prefix[-1]
        if (prior["plan"]["history"] != history
                or prior["plan"]["admission"] != snapshot["admission"]):
            raise tx.RecoveryRequired("profile release bridge source differs")
        verify_successor(prior, plan, bridge=True)
    return terminal


def verify_lineage(root, prefix, plan):
    prior = prefix[-1] if prefix else None
    ref = plan.get("release_bridge_sha256")
    if ref is not None and (prior is None or ref != prior["plan"].get("release_bridge_sha256")):
        verify_release_bridge(root, prefix, plan)
    elif prior is not None:
        verify_successor(prior, plan)


def read_chain(root):
    """Read only the bounded, content-addressed history rooted at the journal."""
    root = tx.protected_dir(root)
    path = root / RECEIPT
    if not path.exists() and not path.is_symlink():
        return []
    latest = tx.read_json(path)
    rows = [validate_receipt(latest, latest["plan"])]
    seen = set()
    while rows[-1]["previous_sha256"] is not None:
        ref = rows[-1]["previous_sha256"]
        if ref in seen or len(rows) >= MAX_HISTORY:
            raise tx.RecoveryRequired("profile history cycle or limit")
        seen.add(ref)
        prior = tx.read_json(archive_path(root, ref))
        if upgrade.digest(prior) != ref:
            raise tx.RecoveryRequired("profile history digest differs")
        rows.append(validate_receipt(prior, prior["plan"]))
    rows.reverse()
    for i, current in enumerate(rows):
        verify_lineage(root, rows[:i], current["plan"])
    return rows


def execute(root, plan, *, confirm, expected_plan_sha256, admit, observe, effects,
            expected_previous_sha256=None):
    """Run exactly one explicit, journaled transition under the existing lock.

    An effect callback never proves its own success. Independent observation
    verifies each phase; a failed or uncertain effect is not retried.
    The resource callback must use receipt-owned files only. No public
    operator path currently calls this function.
    """
    plan = deepcopy(plan)
    validate_plan(plan)
    if confirm != "MCP_PROFILE_TRANSITION" or expected_plan_sha256 != upgrade.digest(plan):
        raise ValueError("exact profile transition confirmation required")
    if set(effects) != set(PHASES[:-1]):
        raise ValueError("fixed API-only transition callbacks required")
    with tx.exclusive(root) as root:
        path = root / RECEIPT
        chain = read_chain(root)
        if chain:
            prior = chain[-1]
            if (expected_previous_sha256 != upgrade.digest(prior) or len(chain) >= MAX_HISTORY):
                raise tx.RecoveryRequired("existing profile transition requires reconciliation")
        elif expected_previous_sha256 is not None:
            raise tx.RecoveryRequired("profile predecessor missing")
        verify_lineage(root, chain, plan)
        if admit() != plan:
            raise tx.RecoveryRequired("fresh profile transition admission differs")
        before = validate_observation(observe(), plan, "BEFORE")
        row = {"schema_version": 1, "plan": plan, "plan_sha256": expected_plan_sha256,
               "status": "RUNNING", "phase": PHASES[0], "completed": [],
               "scheduler": deepcopy(before["scheduler"]), "previous_sha256": expected_previous_sha256}
        if chain:
            archived = archive_path(root, expected_previous_sha256)
            if archived.exists() or archived.is_symlink():
                if tx.read_json(archived) != prior:
                    raise tx.RecoveryRequired("profile predecessor archive differs")
            else:
                tx.atomic_json(archived, prior, replace=False)
        tx.atomic_json(path, row, replace=bool(chain))
        return _continue(root, row, observe, effects)


def _continue(root, row, observe, effects):
    """Execute from a verified durable prefix, never infer effect success."""
    path = root / RECEIPT
    plan = row["plan"]
    try:
        for i in range(len(row["completed"]), len(PHASES)):
            phase = PHASES[i]
            prior = "BEFORE" if i == 0 else PHASES[i-1]
            validate_observation(observe(), plan, prior, row["scheduler"])
            if phase != "VERIFY" and effects[phase]() is not True:
                raise tx.RecoveryRequired("profile transition effect unconfirmed")
            validate_observation(observe(), plan, phase, row["scheduler"])
            row["completed"].append(phase)
            row["phase"] = PHASES[i+1] if i+1 < len(PHASES) else "COMPLETE"
            if phase == "VERIFY":
                row["status"] = "COMMITTED"
            tx.atomic_json(path, row)
    except Exception:
        durable = validate_receipt(tx.read_json(path), plan)
        if durable["status"] != "COMMITTED":
            durable["status"] = "RECOVERY_REQUIRED"
            tx.atomic_json(path, durable)
        raise
    return validate_receipt(tx.read_json(path), plan)


def complete_interrupted(root, plan, *, confirm, expected_receipt_sha256, admit, observe, effects):
    """Explicit completion of a mixed but fully observed state.

    No unattended retry. The same authenticated plan, exact journal digest
    and scheduler identity must still hold. Only the durable prefix or its
    single outstanding effect can be observed; later/unknown states refuse.
    If an outstanding effect is already present, skip it. If the exact
    previous state remains, the operator's explicit completion permits
    that effect once, after persisting a new RUNNING intent.
    """
    plan = deepcopy(plan)
    validate_plan(plan)
    if confirm != "MCP_PROFILE_COMPLETE" or set(effects) != set(PHASES[:-1]):
        raise ValueError("explicit profile completion and fixed callbacks required")
    with tx.exclusive(root) as root:
        chain = read_chain(root)
        if not chain:
            raise tx.RecoveryRequired("profile transition receipt missing")
        row = validate_receipt(chain[-1], plan)
        if (upgrade.digest(row) != expected_receipt_sha256
                or row["status"] not in ("RUNNING", "RECOVERY_REQUIRED")):
            raise tx.RecoveryRequired("profile completion receipt differs")
        if admit() != plan:
            raise tx.RecoveryRequired("fresh profile completion admission differs")
        i = len(row["completed"])
        observed = observe()
        prior = "BEFORE" if i == 0 else PHASES[i-1]
        current = PHASES[i]
        # VERIFY and START_API have identical postconditions. Always run the
        # final independent verification rather than inferring it as done.
        if current != "VERIFY":
            try:
                validate_observation(observed, plan, current, row["scheduler"])
            except tx.RecoveryRequired:
                validate_observation(observed, plan, prior, row["scheduler"])
            else:
                row["completed"].append(current)
                row["phase"] = PHASES[i+1]
        else:
            validate_observation(observed, plan, prior, row["scheduler"])
        row["status"] = "RUNNING"
        tx.atomic_json(root / RECEIPT, row)
        return _continue(root, row, observe, effects)


def reconcile(root, plan, *, confirm, expected_receipt_sha256, observe):
    """Read-only effect reconciliation: confirm exact target or restored source.

    No automatic replay or compensation of uncertain external effects.
    Mixed states and scheduler changes require a separate owned recovery.
    """
    plan = deepcopy(plan)
    if confirm != "MCP_PROFILE_RECONCILE":
        raise ValueError("explicit profile reconciliation required")
    with tx.exclusive(root) as root:
        path = root / RECEIPT
        chain = read_chain(root)
        if not chain:
            raise tx.RecoveryRequired("profile transition receipt missing")
        row = validate_receipt(chain[-1], plan)
        if upgrade.digest(row) != expected_receipt_sha256:
            raise tx.RecoveryRequired("profile transition receipt changed")
        if row["status"] in ("COMMITTED", "ROLLED_BACK"):
            validate_observation(observe(), plan,
                "VERIFY" if row["status"] == "COMMITTED" else "BEFORE", row["scheduler"])
            return row
        observed = observe()
        try:
            validate_observation(observed, plan, "VERIFY", row["scheduler"])
        except tx.RecoveryRequired:
            validate_observation(observed, plan, "BEFORE", row["scheduler"])
            row.update(status="ROLLED_BACK", phase="RESTORED")
        else:
            row.update(status="COMMITTED", phase="COMPLETE", completed=list(PHASES))
        tx.atomic_json(path, row)
        return validate_receipt(tx.read_json(path), plan)
