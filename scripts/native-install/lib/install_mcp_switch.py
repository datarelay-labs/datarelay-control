"""Private same-revision MCP release transition, without database restore.

The existing upgrade receipt remains the sole durable release authority.
No migration, schema provisioning, package changes, configuration writes
or grant mutation are available to this state machine. A concrete host
adapter must independently prove each observation. Public CLI remains gated.
"""
from copy import deepcopy

import install_transaction as tx
import install_upgrade as upgrade

FORWARD = ("QUIESCING", "SWITCHING", "ACTIVATING", "VERIFYING")
DIGEST_FIELDS = ("configuration_receipt_sha256", "profile_history_sha256",
                 "owned_resources_sha256", "grant_state_sha256")


def expected(row, direction, phase):
    source = row["source"]["version"]
    target = row["candidate"]["version"]
    start, end = (source, target) if direction == "forward" else (target, source)
    return {"BEFORE": (start, True), "QUIESCING": (start, False),
            "SWITCHING": (end, False), "ACTIVATING": (end, True),
            "VERIFYING": (end, True)}[phase]


def validate_observation(row, observed, *, version, running, baseline=None):
    if (not isinstance(observed, dict)
            or set(observed) != {"version", "running", "health", "source_admission",
                "candidate_admission", *DIGEST_FIELDS}
            or observed["version"] != version or observed["running"] is not running
            or observed["health"] is not running
            or observed["source_admission"] != row["mcp_request"]["source"]["admission"]
            or observed["candidate_admission"] != row["mcp_compatibility"]["candidate_admission"]
            or observed["configuration_receipt_sha256"] != row["mcp_request"]["source"]["configuration_receipt_sha256"]
            or observed["profile_history_sha256"] != row["mcp_request"]["source"]["profile_history_sha256"]
            or any(not isinstance(observed[k], str) or not tx.DIGEST.fullmatch(observed[k]) for k in DIGEST_FIELDS)
            or baseline is not None and any(observed[k] != baseline[k] for k in DIGEST_FIELDS)):
        raise tx.RecoveryRequired("MCP release observation differs")
    return observed


def validate_execution(row):
    execution = row.get("execution")
    if (not isinstance(execution, dict) or set(execution) != {"schema_version", "kind",
            "baseline", "direction", "completed", "intent", "terminal"}
            or type(execution["schema_version"]) is not int or execution["schema_version"] != 1
            or execution["kind"] != "mcp_same_revision_switch"
            or execution["direction"] not in ("forward", "reverse")
            or not isinstance(execution["completed"], list)
            or execution["completed"] != list(FORWARD[:len(execution["completed"])])):
        raise tx.RecoveryRequired("MCP release execution shape differs")
    baseline = execution["baseline"]
    validate_observation(row, baseline, version=row["source"]["version"], running=True)
    n = len(execution["completed"])
    status = row["status"]
    if status in ("RUNNING", "RECOVERY_REQUIRED"):
        if (n >= len(FORWARD) or execution["intent"] != FORWARD[n]
                or row["phase"] != (FORWARD[n] if execution["direction"] == "forward" else "ROLLING_BACK")
                or execution["terminal"] is not None):
            raise tx.RecoveryRequired("MCP release execution intent differs")
    elif status in ("COMMITTED", "ROLLED_BACK"):
        direction = "forward" if status == "COMMITTED" else "reverse"
        if (execution["direction"] != direction or n != len(FORWARD)
                or execution["intent"] is not None
                or row["phase"] != ("COMPLETE" if direction == "forward" else "ROLLING_BACK")):
            raise tx.RecoveryRequired("MCP release terminal intent differs")
        version, running = expected(row, direction, "VERIFYING")
        validate_observation(row, execution["terminal"], version=version, running=running, baseline=baseline)
    else:
        raise tx.RecoveryRequired("MCP release execution status differs")
    return execution


def terminal_binding(row):
    """Derive the effective version and its preserved source ownership.

    No change to the original install record or optional receipt. Future
    profile activation must independently admit this bridge before effects.
    """
    execution = validate_execution(row)
    if row["status"] not in ("COMMITTED", "ROLLED_BACK"):
        raise tx.RecoveryRequired("MCP release is not terminal")
    forward = row["status"] == "COMMITTED"
    terminal = execution["terminal"]
    return {"active": deepcopy(row["candidate"] if forward else row["source"]),
            "revision": row["candidate_head"] if forward else row["source_revision"],
            "initial_api_profile": "base",
            "effective_admission": deepcopy(terminal["candidate_admission"] if forward else terminal["source_admission"]),
            "ownership_admission": deepcopy(row["mcp_request"]["source"].get(
                "ownership_admission", terminal["source_admission"])),
            "configuration_receipt_sha256": terminal["configuration_receipt_sha256"],
            "profile_history_sha256": terminal["profile_history_sha256"],
            "owned_resources_sha256": terminal["owned_resources_sha256"],
            "grant_state_sha256": terminal["grant_state_sha256"],
            "upgrade_receipt_sha256": upgrade.digest(row),
            "activation_authorized": False}


def _persist(root, original, row, execution, *, status="RUNNING"):
    execution = deepcopy(execution)
    phase = ("ROLLING_BACK" if execution["direction"] == "reverse"
             else "COMPLETE" if status == "COMMITTED" else execution["intent"])
    updated = {**row, "status":status, "phase":phase, "execution":execution}
    upgrade.write(root, original, updated)
    return updated


def _observe(root, row, observe, version, running):
    if tx.current_target(root) != "releases/" + version:
        raise tx.RecoveryRequired("MCP release pointer differs")
    return validate_observation(row, observe(), version=version, running=running,
                                baseline=row["execution"]["baseline"])


def _advance(root, original, row, observe, quiesce, activate):
    """Continue only from a previously verified durable prefix."""
    execution = deepcopy(row["execution"])
    direction = execution["direction"]
    try:
        for index in range(len(execution["completed"]), len(FORWARD)):
            phase = FORWARD[index]
            prior = "BEFORE" if index == 0 else FORWARD[index-1]
            version, running = expected(row, direction, prior)
            _observe(root, row, observe, version, running)
            if phase == "QUIESCING":
                if quiesce() is not True:
                    raise tx.RecoveryRequired("MCP release stop unconfirmed")
            elif phase == "SWITCHING":
                target, _ = expected(row, direction, phase)
                if tx.switch_current(root, expected="releases/"+version, target="releases/"+target) is not True:
                    raise tx.RecoveryRequired("MCP release pointer switch unconfirmed")
            elif phase == "ACTIVATING":
                if activate() is not True:
                    raise tx.RecoveryRequired("MCP release start unconfirmed")
            version, running = expected(row, direction, phase)
            observed = _observe(root, row, observe, version, running)
            execution["completed"].append(phase)
            if phase == "VERIFYING":
                execution.update(intent=None, terminal=observed)
                status = "COMMITTED" if direction == "forward" else "ROLLED_BACK"
            else:
                execution["intent"] = FORWARD[index+1]
                status = "RUNNING"
            row = _persist(root, original, row, execution, status=status)
    except Exception:
        durable = upgrade.read(root, original)
        if durable["status"] == "RUNNING":
            _persist(root, original, durable, durable["execution"], status="RECOVERY_REQUIRED")
        raise
    return row


def execute(root, original, prepared, *, confirm, expected_receipt_sha256,
            admit, observe, quiesce, activate):
    """Explicit first switch. Caller holds canonical lifecycle lock."""
    prepared = deepcopy(prepared)
    if confirm != "SWITCH_MCP_RELEASE" or upgrade.digest(prepared) != expected_receipt_sha256:
        raise ValueError("exact MCP release switch confirmation required")
    if (upgrade.read(root, original) != prepared or prepared["status"] != "PREPARED"
            or admit() != prepared):
        raise tx.RecoveryRequired("MCP release preparation changed")
    if tx.current_target(root) != "releases/" + prepared["source"]["version"]:
        raise tx.RecoveryRequired("MCP source pointer differs")
    baseline = deepcopy(validate_observation(prepared, observe(), version=prepared["source"]["version"], running=True))
    execution = dict(schema_version=1, kind="mcp_same_revision_switch", baseline=baseline,
        direction="forward", completed=[], intent=FORWARD[0], terminal=None)
    row = _persist(root, original, prepared, execution)
    return _advance(root, original, row, observe, quiesce, activate)


def complete(root, original, *, confirm, expected_receipt_sha256, admit, observe, quiesce, activate):
    """Explicit recovery: only exact prior or outstanding postcondition.

    A completed effect is never replayed. Partial service state refuses.
    """
    row = upgrade.read(root, original)
    if (confirm != "COMPLETE_MCP_RELEASE" or upgrade.digest(row) != expected_receipt_sha256
            or row["status"] not in ("RUNNING", "RECOVERY_REQUIRED") or admit(row) is not True):
        raise tx.RecoveryRequired("MCP release completion admission differs")
    execution = deepcopy(validate_execution(row))
    index = len(execution["completed"])
    direction = execution["direction"]
    phase = FORWARD[index]
    prior = "BEFORE" if index == 0 else FORWARD[index-1]
    observed = observe()
    if tx.current_target(root) != "releases/" + observed["version"]:
        raise tx.RecoveryRequired("MCP completion pointer differs")
    if phase != "VERIFYING":
        try:
            version, running = expected(row, direction, phase)
            validate_observation(row, observed, version=version, running=running, baseline=execution["baseline"])
        except tx.RecoveryRequired:
            version, running = expected(row, direction, prior)
            validate_observation(row, observed, version=version, running=running, baseline=execution["baseline"])
        else:
            execution["completed"].append(phase)
            execution["intent"] = FORWARD[index+1]
    else:
        version, running = expected(row, direction, prior)
        validate_observation(row, observed, version=version, running=running, baseline=execution["baseline"])
    row = _persist(root, original, row, execution)
    return _advance(root, original, row, observe, quiesce, activate)


def reverse(root, original, *, confirm, expected_receipt_sha256, admit, observe, quiesce, activate):
    """Explicit compensation of an interrupted forward switch only.

    Source/candidate seals and current grant state must still match. A
    terminal committed upgrade is immutable; later rollback is a separate
    successor event, not rewriting this receipt.
    """
    row = upgrade.read(root, original)
    if (confirm != "REVERSE_INTERRUPTED_MCP_RELEASE" or upgrade.digest(row) != expected_receipt_sha256
            or row["status"] not in ("RUNNING", "RECOVERY_REQUIRED") or admit(row) is not True):
        raise tx.RecoveryRequired("MCP release reversal admission differs")
    execution = deepcopy(validate_execution(row))
    if execution["direction"] != "forward":
        raise tx.RecoveryRequired("MCP reversal already in progress")
    observed = observe()
    if tx.current_target(root) != "releases/" + observed["version"]:
        raise tx.RecoveryRequired("MCP reversal pointer differs")
    index = len(execution["completed"])
    direction = execution["direction"]
    prior = "BEFORE" if index == 0 else FORWARD[index-1]
    possible = {expected(row, direction, prior), expected(row, direction, FORWARD[index])}
    state = observed["version"], observed["running"]
    if state not in possible:
        raise tx.RecoveryRequired("MCP reversal state differs from durable intent")
    validate_observation(row, observed, version=state[0], running=state[1], baseline=execution["baseline"])
    execution.update(direction="reverse", completed=[], intent=FORWARD[0], terminal=None)
    if state == (row["source"]["version"], True):
        execution.update(completed=list(FORWARD), intent=None, terminal=observed)
        return _persist(root, original, row, execution, status="ROLLED_BACK")
    if state == (row["source"]["version"], False):
        execution.update(completed=list(FORWARD[:2]), intent="ACTIVATING")
    elif state == (row["candidate"]["version"], False):
        execution.update(completed=list(FORWARD[:1]), intent="SWITCHING")
    row = _persist(root, original, row, execution)
    return _advance(root, original, row, observe, quiesce, activate)
