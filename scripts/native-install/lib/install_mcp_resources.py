"""Private MCP configuration ownership and effective resource admission.

The host lifecycle lock and a fresh authenticated admission are prerequisites.
This module has no CLI or service/schema effects. It never replaces operator
files and only compensates a configuration with recorded inode provenance.
"""
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

import install_mcp_admission as admission
import install_transaction as tx
import install_service as services

CONFIG = "native-mcp.json"
RECEIPT = ".install-mcp-config.json"
DIGESTS = ("artifact_sha256", "runtime_profile_lock_sha256", "release_tree_sha256",
           "payload_inventory_sha256", "plan_sha256", "configuration_sha256",
           "product_configuration_sha256")


def binding(evidence):
    if (set(evidence) != set(DIGESTS) | {"installation_authorized", "runtime_profile",
            "schema_version", "database_oid", "server_version", "issuer", "catalog", "role", "revision"}
            or evidence.get("installation_authorized") is not False
            or evidence.get("runtime_profile") != "mcp"
            or type(evidence.get("schema_version")) is not int or evidence["schema_version"] != 1
            or type(evidence.get("database_oid")) is not int or evidence["database_oid"] <= 0
            or type(evidence.get("server_version")) is not int
            or not 160000 <= evidence["server_version"] < 170000
            or any(not isinstance(evidence.get(key), str) or not tx.DIGEST.fullmatch(evidence[key])
                   for key in DIGESTS)
            or any(not isinstance(evidence.get(key), str) or not evidence[key]
                   for key in ("issuer", "catalog", "role", "revision"))):
        raise ValueError("incomplete MCP resource admission evidence")
    # Exact digest of the non-secret admission projection; never store raw
    # operator configuration or the product database URL in the receipt.
    return hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def identity(info):
    return dict(device=info.st_dev, inode=info.st_ino, uid=info.st_uid,
                gid=info.st_gid, mode=stat.S_IMODE(info.st_mode))


def checked_directory(directory, expected):
    path = tx.protected_dir(directory)
    if identity(path.stat()) != expected:
        raise tx.RecoveryRequired("MCP configuration directory identity differs")
    return path


def read_owned(path, row):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        raw = stream.read(8193)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o640
                or identity(info) != row.get("identity") or not 0 < len(raw) <= 8192
                or hashlib.sha256(raw).hexdigest() != row.get("configuration_sha256")):
            raise tx.RecoveryRequired("MCP configuration ownership differs")
    return raw


def receipt_record(directory, journal, evidence, *, directory_identity, service_gid):
    directory = checked_directory(directory, directory_identity)
    receipt = tx.read_json(tx.protected_dir(journal) / RECEIPT)
    if (set(receipt) != {"schema_version", "runtime_profile", "admission_sha256",
                        "configuration_sha256", "directory_identity", "service_gid",
                        "status", "identity"}
            or type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1
            or receipt["runtime_profile"] != "mcp"
            or receipt["admission_sha256"] != binding(evidence)
            or receipt["configuration_sha256"] != evidence["configuration_sha256"]
            or receipt["directory_identity"] != directory_identity
            or receipt["service_gid"] != service_gid
            or not isinstance(receipt["identity"], dict)
            or receipt["identity"].get("gid") != service_gid
            or receipt["status"] not in ("PUBLISHING", "PUBLISHED", "REMOVING", "REMOVED")):
        raise tx.RecoveryRequired("MCP configuration receipt differs")
    return directory, receipt


def inspect(directory, journal, evidence, *, directory_identity, service_gid):
    directory, receipt = receipt_record(directory, journal, evidence,
        directory_identity=directory_identity, service_gid=service_gid)
    if receipt["status"] != "PUBLISHED":
        raise tx.RecoveryRequired("MCP configuration publication incomplete")
    read_owned(directory / CONFIG, receipt)
    return receipt


def reconcile_publication(directory, journal, evidence, *, directory_identity, service_gid):
    """Confirm interrupted publication only when its recorded inode is present.

    An absent destination does not imply success, and is not recreated.
    A mismatching destination is retained untouched.
    """
    directory, row = receipt_record(directory, journal, evidence,
        directory_identity=directory_identity, service_gid=service_gid)
    if row["status"] not in ("PUBLISHING", "PUBLISHED"):
        raise tx.RecoveryRequired("MCP configuration is not a publication candidate")
    read_owned(directory / CONFIG, row)
    if row["status"] == "PUBLISHING":
        row["status"] = "PUBLISHED"
        tx.atomic_json(Path(journal) / RECEIPT, row)
    return inspect(directory, journal, evidence, directory_identity=directory_identity,
                   service_gid=service_gid)


def remove_owned(directory, journal, evidence, *, directory_identity, service_gid):
    """Compensate only a receipt-owned config after the caller stops its API.

    Keep the terminal receipt; absence alone cannot authorize re-enablement.
    The grant catalog is not accessed.
    """
    directory, row = receipt_record(directory, journal, evidence,
        directory_identity=directory_identity, service_gid=service_gid)
    target = directory / CONFIG
    path = Path(journal) / RECEIPT
    present = target.exists() or target.is_symlink()
    if row["status"] == "REMOVED":
        if present:
            raise tx.RecoveryRequired("removed MCP configuration reappeared")
        return row
    if present:
        read_owned(target, row)
    elif row["status"] == "PUBLISHED":
        raise tx.RecoveryRequired("published MCP configuration unexpectedly missing")
    row["status"] = "REMOVING"
    tx.atomic_json(path, row)
    checked_directory(directory, directory_identity)
    if present:
        read_owned(target, row)
        target.unlink()
        tx.sync_dir(directory)
    elif target.exists() or target.is_symlink():
        raise tx.RecoveryRequired("MCP configuration appeared during compensation")
    row["status"] = "REMOVED"
    tx.atomic_json(path, row)
    return row


def publish(directory, journal, operator_config, evidence, *, directory_identity, service_gid):
    directory = checked_directory(directory, directory_identity)
    journal = tx.protected_dir(journal)
    target, receipt_path = directory / CONFIG, journal / RECEIPT
    if (type(service_gid) is not int or service_gid < 0
            or directory_identity.get("gid") != service_gid):
        raise ValueError("existing service group required")
    digest = binding(evidence)
    raw, source_identity = admission.protected_configuration(operator_config)
    if hashlib.sha256(raw).hexdigest() != evidence["configuration_sha256"]:
        raise tx.RecoveryRequired("MCP admitted configuration changed")
    if any(p.exists() or p.is_symlink() for p in (target, receipt_path)):
        raise tx.RecoveryRequired("existing MCP configuration or receipt; reconcile first")
    fd, name = tempfile.mkstemp(prefix=".native-mcp-", dir=directory)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchown(stream.fileno(), os.geteuid(), service_gid)
            os.fchmod(stream.fileno(), 0o640)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            owned = identity(os.fstat(stream.fileno()))
        row = dict(schema_version=1, runtime_profile="mcp", admission_sha256=digest,
                   configuration_sha256=evidence["configuration_sha256"], directory_identity=directory_identity,
                   service_gid=service_gid, identity=owned, status="PUBLISHING")
        tx.atomic_json(receipt_path, row, replace=False)
        checked_directory(directory, directory_identity)
        if admission.protected_configuration(operator_config) != (raw, source_identity):
            raise tx.RecoveryRequired("MCP operator configuration changed before publication")
        tx.rename_noreplace(temporary, target)
        tx.sync_dir(directory)
        row["status"] = "PUBLISHED"
        tx.atomic_json(receipt_path, row)
        return inspect(directory, journal, evidence, directory_identity=directory_identity,
                       service_gid=service_gid)
    finally:
        temporary.unlink(missing_ok=True)


def effective_resources(release, directory, journal, evidence, *, directory_identity, service_gid,
                        dedicated, systemd, tmpfiles, replacements=(), historical_digests=None):
    """Verify selected optional resources against existing unit ownership."""
    config = inspect(directory, journal, evidence, directory_identity=directory_identity,
                     service_gid=service_gid)
    paths = services.verify_published_files(release, journal, dedicated=dedicated, with_mcp=True,
        replacements=replacements, historical_digests=historical_digests,
        systemd=systemd, tmpfiles=tmpfiles)
    return {"runtime_profile": "mcp", "admission_sha256": binding(evidence),
            "configuration": config, "unit_paths": paths, "installation_authorized": False}


DROPIN_RECEIPT = ".install-mcp-dropin.json"


def dropin_projection(release, directory, journal, evidence, *, directory_identity,
                      service_gid, dedicated, systemd, tmpfiles, enabled, replacements=(),
                      historical_digests=None):
    """Observe immutable base units plus the separately owned API overlay.

    Configuration stays installed when the API is disabled, so grant
    state and explicit operator configuration are not reset. The base
    receipt is never edited to relabel its original ownership.
    """
    if type(enabled) is not bool:
        raise ValueError("explicit API profile required")
    config = inspect(directory, journal, evidence, directory_identity=directory_identity,
                     service_gid=service_gid)
    services.verify_published_files(release, journal, dedicated=dedicated,
        replacements=replacements, historical_digests=historical_digests,
        systemd=systemd, tmpfiles=tmpfiles)
    parent = Path(systemd) / (services.API + ".d")
    target = parent / services.MCP_DROPIN
    expected = {services.DEDICATED_DROPIN} if dedicated else set()
    path = Path(journal) / DROPIN_RECEIPT
    body = (release / services.expected_file_paths(dedicated=dedicated, with_mcp=True)[
        ("unit", services.API + ".d/" + services.MCP_DROPIN)]).read_bytes()
    digest = hashlib.sha256(body).hexdigest()
    if path.exists() or path.is_symlink():
        row = tx.read_json(path)
        if (set(row) != {"schema_version", "admission_sha256", "directory_identity", "sha256",
                        "status", "file_identity"}
                or type(row["schema_version"]) is not int or row["schema_version"] != 1
                or row["admission_sha256"] != binding(evidence)
                or row["sha256"] != digest or row["status"] != ("ENABLED" if enabled else "DISABLED")):
            raise tx.RecoveryRequired("MCP drop-in receipt differs")
        checked_directory(parent, row["directory_identity"])
        if enabled:
            info, actual = services.checked_file(target)
            if identity(info) != row["file_identity"] or actual != digest:
                raise tx.RecoveryRequired("MCP drop-in ownership differs")
            expected.add(services.MCP_DROPIN)
        elif row["file_identity"] is not None:
            raise tx.RecoveryRequired("disabled MCP drop-in identity differs")
    elif enabled:
        raise tx.RecoveryRequired("unowned MCP drop-in")
    elif not dedicated and (parent.exists() or parent.is_symlink()):
        raise tx.RecoveryRequired("unowned API drop-in directory")
    if parent.exists() or parent.is_symlink():
        tx.protected_dir(parent)
        if {p.name for p in parent.iterdir()} != expected:
            raise tx.RecoveryRequired("API drop-in inventory differs")
    elif expected:
        raise tx.RecoveryRequired("API drop-in directory missing")
    # Logical digest is stable over receipt-owned inode replacements. The
    # independent observation above validates actual inode provenance.
    return {"profile": "mcp" if enabled else "base", "admission_sha256": binding(evidence),
            "config_sha256": config["configuration_sha256"], "dropin_sha256": digest if enabled else None,
            "base_units_sha256": hashlib.sha256(json.dumps([
                [kind, name, sha] for (kind, name), sha in sorted(
                    services.expected_file_digests(release, dedicated=dedicated).items())],
                 separators=(",", ":")).encode()).hexdigest()}


def change_dropin(release, directory, journal, evidence, *, directory_identity,
                  service_gid, dedicated, systemd, tmpfiles, enable, replacements=(),
                  historical_digests=None):
    """Private file primitive: caller has stopped only the API under lock.

    An incomplete publication/removal is left for exact receipt recovery.
    No service commands or grant catalog operations are performed here.
    """
    if type(enable) is not bool:
        raise ValueError("explicit API profile required")
    options = dict(directory_identity=directory_identity, service_gid=service_gid,
        dedicated=dedicated, systemd=systemd, tmpfiles=tmpfiles, replacements=replacements,
        historical_digests=historical_digests)
    dropin_projection(release, directory, journal, evidence, enabled=not enable, **options)
    parent = tx.protected_dir(systemd) / (services.API + ".d")
    target = parent / services.MCP_DROPIN
    path = tx.protected_dir(journal) / DROPIN_RECEIPT
    body = (release / services.expected_file_paths(dedicated=dedicated, with_mcp=True)[
        ("unit", services.API + ".d/" + services.MCP_DROPIN)]).read_bytes()
    if path.exists():
        row = tx.read_json(path)
    else:
        row = {"schema_version": 1, "admission_sha256": binding(evidence),
               "directory_identity": None, "sha256": hashlib.sha256(body).hexdigest(),
               "status": "CREATING", "file_identity": None}
        tx.atomic_json(path, row, replace=False)
        if not dedicated:
            parent.mkdir(mode=0o755)
            tx.sync_dir(parent.parent)
        row["directory_identity"] = identity(tx.protected_dir(parent).stat())
        row["status"] = "DISABLED"
        tx.atomic_json(path, row)
    checked_directory(parent, row["directory_identity"])
    if enable:
        fd, name = tempfile.mkstemp(prefix=".native-mcp-", dir=parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                os.fchmod(stream.fileno(), 0o644)
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
                row["file_identity"] = identity(os.fstat(stream.fileno()))
            row["status"] = "ENABLING"
            tx.atomic_json(path, row)
            checked_directory(parent, row["directory_identity"])
            tx.rename_noreplace(temporary, target)
            tx.sync_dir(parent)
            row["status"] = "ENABLED"
            tx.atomic_json(path, row)
        finally:
            temporary.unlink(missing_ok=True)
    else:
        row["status"] = "DISABLING"
        tx.atomic_json(path, row)
        checked_directory(parent, row["directory_identity"])
        info, actual = services.checked_file(target)
        if identity(info) != row["file_identity"] or actual != row["sha256"]:
            raise tx.RecoveryRequired("MCP drop-in changed before disable")
        target.unlink()
        tx.sync_dir(parent)
        row.update(status="DISABLED", file_identity=None)
        tx.atomic_json(path, row)
    return dropin_projection(release, directory, journal, evidence, enabled=enable, **options)


def reconcile_dropin(release, directory, journal, evidence, *, directory_identity,
                     service_gid, dedicated, systemd, tmpfiles, replacements=(),
                     historical_digests=None):
    """Resolve only recorded file intent from exact observable ownership.

    A CREATING directory without its recorded inode is ambiguous. No file
    operation is replayed, and foreign files are never removed or adopted.
    Caller holds the existing lifecycle lock and verifies API quiescence.
    """
    options = dict(directory_identity=directory_identity, service_gid=service_gid,
        dedicated=dedicated, systemd=systemd, tmpfiles=tmpfiles, replacements=replacements,
        historical_digests=historical_digests)
    inspect(directory, journal, evidence, directory_identity=directory_identity, service_gid=service_gid)
    services.verify_published_files(release, journal, dedicated=dedicated, replacements=replacements,
        historical_digests=historical_digests, systemd=systemd, tmpfiles=tmpfiles)
    path = tx.protected_dir(journal) / DROPIN_RECEIPT
    row = tx.read_json(path)
    if row.get("status") in ("ENABLED", "DISABLED"):
        return dropin_projection(release, directory, journal, evidence,
            enabled=row["status"] == "ENABLED", **options)
    body = (release / services.expected_file_paths(dedicated=dedicated, with_mcp=True)[
        ("unit", services.API + ".d/" + services.MCP_DROPIN)]).read_bytes()
    if (set(row) != {"schema_version", "admission_sha256", "directory_identity", "sha256",
                     "status", "file_identity"}
            or type(row["schema_version"]) is not int or row["schema_version"] != 1
            or row["admission_sha256"] != binding(evidence)
            or row["sha256"] != hashlib.sha256(body).hexdigest()
            or row["status"] not in ("ENABLING", "DISABLING")
            or not isinstance(row["file_identity"], dict)):
        raise tx.RecoveryRequired("uncertain MCP drop-in intent")
    parent = checked_directory(Path(systemd) / (services.API + ".d"), row["directory_identity"])
    target = parent / services.MCP_DROPIN
    present = target.exists() or target.is_symlink()
    expected = {services.DEDICATED_DROPIN} if dedicated else set()
    if present:
        expected.add(services.MCP_DROPIN)
        info, actual = services.checked_file(target)
        if identity(info) != row["file_identity"] or actual != row["sha256"]:
            raise tx.RecoveryRequired("uncertain MCP drop-in ownership")
    if {p.name for p in parent.iterdir()} != expected:
        raise tx.RecoveryRequired("uncertain API drop-in inventory")
    row["status"] = "ENABLED" if present else "DISABLED"
    if not present:
        row["file_identity"] = None
    tx.atomic_json(path, row)
    return dropin_projection(release, directory, journal, evidence, enabled=present, **options)
